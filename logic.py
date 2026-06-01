"""Function-block (LOGO!-style) logic engine for the PiFace Digital 2.

A *program* is a directed graph of blocks. Each block has named input and
output ports. Connections route an output port of one block to an input port
of another. The engine evaluates the graph once per scan-cycle (~50 ms):

    1. read PiFace inputs
    2. evaluate blocks in topological order
       (back-edges -- e.g. RS-FF feedback -- use the previous cycle's value)
    3. write managed output pins to the PiFace

While a program runs, the pins driven by ``output`` blocks are *locked* --
manual toggles via the regular UI are refused on those pins (Variante A).
Other pins remain free.
"""
from __future__ import annotations

import datetime
import logging
import threading
import time

log = logging.getLogger(__name__)

# ----------------------------------------------------------------------------
# Block catalogue -- consumed by the frontend to build the palette/properties.
# ----------------------------------------------------------------------------

# Each entry:
#   category, label, inputs (list of port names), outputs (list of port names),
#   params: dict of name -> {type, default, label, min?, max?}, help (short text)
BLOCK_DEFS: dict[str, dict] = {}


def _def(t: str, **kw) -> None:
    BLOCK_DEFS[t] = kw


# --- IO ---
_def("input",
     category="io", label="Eingang",
     inputs=[], outputs=["out"],
     params={"pin": {"type": "int", "min": 0, "max": 7, "default": 0, "label": "Pin"}},
     help="Liest einen PiFace-Eingang (0-7). Pin 0-3 = Onboard-Switches.")

_def("output",
     category="io", label="Ausgang",
     inputs=["in"], outputs=[],
     params={"pin": {"type": "int", "min": 0, "max": 7, "default": 0, "label": "Pin"}},
     help="Schreibt auf einen PiFace-Ausgang (0-7). Pin 0+1 = Relais.")

# --- Constants ---
_def("const_high",
     category="constants", label="1 (High)",
     inputs=[], outputs=["out"], params={},
     help="Konstante 1.")
_def("const_low",
     category="constants", label="0 (Low)",
     inputs=[], outputs=["out"], params={},
     help="Konstante 0.")

# --- Logic gates (AND/OR/NAND/NOR have 4 inputs; unconnected -> neutral) ---
for _g, _lbl in (("and", "AND"), ("or", "OR"), ("nand", "NAND"), ("nor", "NOR")):
    _def(_g, category="logic", label=_lbl,
         inputs=["a", "b", "c", "d"], outputs=["out"], params={},
         help=f"{_lbl} mit bis zu 4 Eingängen. Unbenutzte Ports = neutral.")

_def("xor", category="logic", label="XOR",
     inputs=["a", "b"], outputs=["out"], params={},
     help="Exklusiv-Oder (genau einer der beiden Eingänge ist 1).")

_def("not", category="logic", label="NOT",
     inputs=["in"], outputs=["out"], params={},
     help="Negation.")

# --- Timers ---
_def("ton", category="timers", label="Einschaltverzögerung",
     inputs=["in"], outputs=["out"],
     params={"delay_ms": {"type": "int", "min": 0, "max": 600000, "default": 1000,
                          "label": "Verzögerung (ms)"}},
     help="Ausgang wird `delay_ms` nach dem Aktivieren des Eingangs gesetzt.")

_def("tof", category="timers", label="Ausschaltverzögerung",
     inputs=["in"], outputs=["out"],
     params={"delay_ms": {"type": "int", "min": 0, "max": 600000, "default": 1000,
                          "label": "Verzögerung (ms)"}},
     help="Ausgang bleibt `delay_ms` nach Eingangs-Aus noch aktiv.")

_def("tp", category="timers", label="Impulsglied",
     inputs=["in"], outputs=["out"],
     params={"pulse_ms": {"type": "int", "min": 10, "max": 600000, "default": 1000,
                          "label": "Impulsdauer (ms)"}},
     help="Steigende Flanke startet einen festen Impuls. Re-Trigger während Impuls wird ignoriert.")

_def("stairwell", category="timers", label="Treppenlichtschalter",
     inputs=["trig"], outputs=["out"],
     params={"duration_ms": {"type": "int", "min": 100, "max": 3600000, "default": 60000,
                             "label": "Dauer (ms)"}},
     help="Steigende Flanke an `trig` lässt Ausgang für `duration_ms` an. Re-Trigger verlängert.")

_def("blinker", category="timers", label="Blinker",
     inputs=["enable"], outputs=["out"],
     params={"on_ms":  {"type": "int", "min": 10, "max": 60000, "default": 500, "label": "EIN-Zeit (ms)"},
             "off_ms": {"type": "int", "min": 10, "max": 60000, "default": 500, "label": "AUS-Zeit (ms)"}},
     help="Asynchroner Pulsgeber: blinkt während `enable=1` mit On/Off-Zeit.")

# --- Counter ---
_def("counter", category="counter", label="Zähler",
     inputs=["up", "down", "reset"], outputs=["out", "value"],
     params={"threshold": {"type": "int", "min": 1, "max": 9999, "default": 5, "label": "Schwelle"}},
     help="Steigende Flanke an up/down zählt. `out` = (value ≥ threshold). reset=1 nullt.")

# --- Memory ---
_def("marker", category="memory", label="Merker",
     inputs=["set"], outputs=["out"],
     params={"name": {"type": "string", "default": "M1", "label": "Name"}},
     help="Durchgang mit Name -- nützlich um Signale zu beschriften.")

_def("rs_ff", category="memory", label="RS-Flipflop",
     inputs=["s", "r"], outputs=["out"],
     params={},
     help="Setzen via S, Rücksetzen via R. R hat Priorität (RS-Verhalten).")

# --- Edge detection ---
_def("edge_rise", category="edges", label="Steigende Flanke",
     inputs=["in"], outputs=["out"], params={},
     help="Ausgang ist genau einen Zyklus 1 bei 0→1-Wechsel des Eingangs.")

_def("edge_fall", category="edges", label="Fallende Flanke",
     inputs=["in"], outputs=["out"], params={},
     help="Ausgang ist genau einen Zyklus 1 bei 1→0-Wechsel des Eingangs.")

# --- Schedule ---
_def("schedule", category="time", label="Wochenzeitschalter",
     inputs=[], outputs=["out"],
     params={"on_time":  {"type": "string", "default": "08:00", "label": "EIN (HH:MM)"},
             "off_time": {"type": "string", "default": "18:00", "label": "AUS (HH:MM)"},
             "days":     {"type": "string", "default": "1,2,3,4,5", "label": "Wochentage 1=Mo..7=So"}},
     help="Ausgang ist 1 wenn aktuelle Zeit innerhalb [on_time, off_time) und Wochentag erlaubt.")

# --- Extended Memory / Logic ---
_def("d_ff", category="memory", label="D-Flipflop",
     inputs=["d", "clk", "reset"], outputs=["q", "qn"],
     params={},
     help="D übernimmt mit steigender Flanke an clk. reset=1 setzt q=0.")

_def("jk_ff", category="memory", label="JK-Flipflop",
     inputs=["j", "k", "clk", "reset"], outputs=["q", "qn"],
     params={},
     help="JK mit steigender Flanke: 00 hold, 01 reset, 10 set, 11 toggle.")

_def("shift_reg", category="memory", label="Schieberegister",
     inputs=["data", "clk", "reset"], outputs=["q0", "q1", "q2", "q3", "q4", "q5", "q6", "q7"],
     params={"width": {"type": "int", "min": 2, "max": 8, "default": 8, "label": "Bit-Breite"}},
     help="8-Bit Schieberegister, mit steigender clk wandert data durch Q0..Q7.")

_def("hour_meter", category="counter", label="Betriebsstundenzähler",
     inputs=["enable", "reset"], outputs=["out"],
     params={"threshold_s": {"type": "int", "min": 1, "max": 999999999, "default": 3600, "label": "Schwelle (Sekunden)"}},
     help="Akkumuliert Sekunden während enable=1. out=1 bei Erreichen der Schwelle. reset nullt.")

# --- Switch debounce ---
_def("debounce", category="edges", label="Entprellung",
     inputs=["in"], outputs=["out"],
     params={"ms": {"type": "int", "min": 5, "max": 5000, "default": 50, "label": "Stabilzeit (ms)"}},
     help="Eingang muss `ms` lang stabil sein, bevor Ausgang folgt -- gegen prellende Schalter.")

# --- Software test switches (Frontend pushes state to engine) ---
_def("test_in", category="io", label="Test-Schalter",
     inputs=[], outputs=["out"],
     params={"index": {"type": "int", "min": 0, "max": 7, "default": 0, "label": "Test-Index 0..7"}},
     help="Virtueller Eingang -- per Klick in der UI auf 1 oder 0 gesetzt. Kein HW-Pin.")

# --- DS18B20 1-Wire temperature ---
_def("ds18b20", category="io", label="DS18B20 Temp",
     inputs=[], outputs=["out", "value"],
     params={"sensor_id": {"type": "string", "default": "auto", "label": "Sensor-ID oder 'auto'"},
             "threshold_c": {"type": "int", "min": -50, "max": 150, "default": 25, "label": "Schwelle °C"},
             "above": {"type": "int", "min": 0, "max": 1, "default": 1, "label": "1=above, 0=below"}},
     help="Liest DS18B20 vom 1-Wire-Bus. out=1 wenn Temp über/unter Schwelle. value enthält °C × 100.")

# --- Direct Pi GPIO ---
_def("gpio_in", category="io", label="Pi-GPIO Eingang",
     inputs=[], outputs=["out"],
     params={"pin": {"type": "int", "min": 0, "max": 27, "default": 17, "label": "BCM-GPIO 0..27"},
             "pullup": {"type": "int", "min": 0, "max": 1, "default": 1, "label": "Pull-Up 1=an"}},
     help="Direkter Pi-GPIO als Eingang (nicht PiFace).")

_def("gpio_out", category="io", label="Pi-GPIO Ausgang",
     inputs=["in"], outputs=[],
     params={"pin": {"type": "int", "min": 0, "max": 27, "default": 27, "label": "BCM-GPIO 0..27"}},
     help="Direkter Pi-GPIO als Ausgang.")

# --- Pattern player as logic action ---
_def("pattern_start", category="time", label="Pattern starten",
     inputs=["trig"], outputs=["running"],
     params={"name": {"type": "string", "default": "Lauflicht", "label": "Pattern-Name"}},
     help="Steigende Flanke an trig startet das benannte Pattern. running=1 solange Pattern läuft.")


# ----------------------------------------------------------------------------
# Block evaluators
# ----------------------------------------------------------------------------

def _b(v) -> bool:
    """Coerce a wire value to bool, treating None as False."""
    return bool(v) if v is not None else False


def _eval_input(blk, inp, st, ctx):
    pin = int(blk["params"].get("pin", 0))
    return {"out": bool(ctx["piface_inputs"] & (1 << pin))}, st


def _eval_output(blk, inp, st, ctx):
    pin = int(blk["params"].get("pin", 0))
    if _b(inp.get("in")):
        ctx["target"] |= (1 << pin)
    ctx["managed"] |= (1 << pin)
    return {}, st


def _eval_const_high(blk, inp, st, ctx):
    return {"out": True}, st


def _eval_const_low(blk, inp, st, ctx):
    return {"out": False}, st


def _eval_and(blk, inp, st, ctx):
    # Missing port = neutral (True for AND)
    vals = [inp.get(p) for p in ("a", "b", "c", "d")]
    return {"out": all(True if v is None else _b(v) for v in vals)}, st


def _eval_or(blk, inp, st, ctx):
    vals = [inp.get(p) for p in ("a", "b", "c", "d")]
    return {"out": any(_b(v) for v in vals)}, st


def _eval_nand(blk, inp, st, ctx):
    out, _ = _eval_and(blk, inp, st, ctx)
    return {"out": not out["out"]}, st


def _eval_nor(blk, inp, st, ctx):
    out, _ = _eval_or(blk, inp, st, ctx)
    return {"out": not out["out"]}, st


def _eval_xor(blk, inp, st, ctx):
    return {"out": _b(inp.get("a")) != _b(inp.get("b"))}, st


def _eval_not(blk, inp, st, ctx):
    return {"out": not _b(inp.get("in"))}, st


def _eval_ton(blk, inp, st, ctx):
    in_v = _b(inp.get("in"))
    delay = int(blk["params"].get("delay_ms", 1000)) / 1000.0
    timer = st.get("timer", 0.0)
    if in_v:
        timer += ctx["dt"]
    else:
        timer = 0.0
    out = in_v and timer >= delay
    return {"out": out}, {"timer": timer}


def _eval_tof(blk, inp, st, ctx):
    in_v = _b(inp.get("in"))
    delay = int(blk["params"].get("delay_ms", 1000)) / 1000.0
    last_in = st.get("last_in", False)
    off_timer = st.get("off_timer", delay + 1.0)  # start "expired"

    if in_v:
        off_timer = 0.0
        out = True
    else:
        if last_in:
            off_timer = 0.0
        off_timer += ctx["dt"]
        out = off_timer < delay

    return {"out": out}, {"last_in": in_v, "off_timer": off_timer}


def _eval_tp(blk, inp, st, ctx):
    in_v = _b(inp.get("in"))
    last_in = st.get("last_in", False)
    pulse_ms = int(blk["params"].get("pulse_ms", 1000))
    pulse_t = st.get("pulse_t", -1.0)  # -1 = idle

    if in_v and not last_in and pulse_t < 0:
        pulse_t = 0.0

    out = False
    if pulse_t >= 0:
        pulse_t += ctx["dt"] * 1000
        if pulse_t >= pulse_ms:
            pulse_t = -1.0
        else:
            out = True

    return {"out": out}, {"last_in": in_v, "pulse_t": pulse_t}


def _eval_stairwell(blk, inp, st, ctx):
    trig = _b(inp.get("trig"))
    last_trig = st.get("last_trig", False)
    dur = int(blk["params"].get("duration_ms", 60000))
    timer = st.get("timer", -1.0)

    if trig and not last_trig:
        timer = 0.0  # (re-)start

    out = False
    if timer >= 0:
        timer += ctx["dt"] * 1000
        if timer >= dur:
            timer = -1.0
        else:
            out = True

    return {"out": out}, {"last_trig": trig, "timer": timer}


def _eval_blinker(blk, inp, st, ctx):
    enable = _b(inp.get("enable"))
    on_ms = int(blk["params"].get("on_ms", 500))
    off_ms = int(blk["params"].get("off_ms", 500))
    phase = st.get("phase", 0.0)
    high = st.get("high", True)

    if not enable:
        return {"out": False}, {"phase": 0.0, "high": True}

    phase += ctx["dt"] * 1000
    if high and phase >= on_ms:
        phase = 0.0
        high = False
    elif (not high) and phase >= off_ms:
        phase = 0.0
        high = True

    return {"out": high}, {"phase": phase, "high": high}


def _eval_counter(blk, inp, st, ctx):
    up = _b(inp.get("up"))
    dn = _b(inp.get("down"))
    rs = _b(inp.get("reset"))
    thr = int(blk["params"].get("threshold", 5))

    last_up = st.get("last_up", False)
    last_dn = st.get("last_dn", False)
    value = st.get("value", 0)

    if rs:
        value = 0
    else:
        if up and not last_up:
            value += 1
        if dn and not last_dn:
            value -= 1

    return {"out": value >= thr, "value": value}, {"last_up": up, "last_dn": dn, "value": value}


def _eval_marker(blk, inp, st, ctx):
    return {"out": _b(inp.get("set"))}, st


def _eval_rs_ff(blk, inp, st, ctx):
    s = _b(inp.get("s"))
    r = _b(inp.get("r"))
    q = st.get("q", False)
    if r:
        q = False
    elif s:
        q = True
    return {"out": q}, {"q": q}


def _eval_edge_rise(blk, inp, st, ctx):
    in_v = _b(inp.get("in"))
    last = st.get("last_in", False)
    return {"out": in_v and not last}, {"last_in": in_v}


def _eval_edge_fall(blk, inp, st, ctx):
    in_v = _b(inp.get("in"))
    last = st.get("last_in", False)
    return {"out": (not in_v) and last}, {"last_in": in_v}


def _eval_schedule(blk, inp, st, ctx):
    p = blk["params"]
    try:
        on_h, on_m = (int(x) for x in str(p.get("on_time", "08:00")).split(":"))
        off_h, off_m = (int(x) for x in str(p.get("off_time", "18:00")).split(":"))
        days = {int(x.strip()) for x in str(p.get("days", "1,2,3,4,5")).split(",") if x.strip()}
    except ValueError:
        return {"out": False}, st

    now = datetime.datetime.fromtimestamp(ctx["wall_now"])
    if now.isoweekday() not in days:
        return {"out": False}, st

    cur = now.hour * 60 + now.minute
    on_ = on_h * 60 + on_m
    off_ = off_h * 60 + off_m
    if on_ <= off_:
        out = on_ <= cur < off_
    else:
        out = cur >= on_ or cur < off_
    return {"out": out}, st


def _eval_d_ff(blk, inp, st, ctx):
    d = _b(inp.get("d"))
    clk = _b(inp.get("clk"))
    r = _b(inp.get("reset"))
    last_clk = st.get("last_clk", False)
    q = st.get("q", False)
    if r:
        q = False
    elif clk and not last_clk:
        q = d
    return {"q": q, "qn": not q}, {"last_clk": clk, "q": q}


def _eval_jk_ff(blk, inp, st, ctx):
    j = _b(inp.get("j"))
    k = _b(inp.get("k"))
    clk = _b(inp.get("clk"))
    r = _b(inp.get("reset"))
    last_clk = st.get("last_clk", False)
    q = st.get("q", False)
    if r:
        q = False
    elif clk and not last_clk:
        if j and k:
            q = not q
        elif j:
            q = True
        elif k:
            q = False
        # 00 = hold
    return {"q": q, "qn": not q}, {"last_clk": clk, "q": q}


def _eval_shift_reg(blk, inp, st, ctx):
    data = _b(inp.get("data"))
    clk = _b(inp.get("clk"))
    r = _b(inp.get("reset"))
    width = max(2, min(8, int(blk["params"].get("width", 8))))
    bits = st.get("bits", [False] * 8)
    last_clk = st.get("last_clk", False)
    if r:
        bits = [False] * 8
    elif clk and not last_clk:
        bits = [data] + bits[:-1]
        # zero out beyond width
        for i in range(width, 8):
            bits[i] = False
    return ({f"q{i}": bool(bits[i]) for i in range(8)},
            {"last_clk": clk, "bits": bits})


def _eval_hour_meter(blk, inp, st, ctx):
    en = _b(inp.get("enable"))
    r = _b(inp.get("reset"))
    thr = int(blk["params"].get("threshold_s", 3600))
    acc = st.get("acc", 0.0)
    if r:
        acc = 0.0
    elif en:
        acc += ctx["dt"]
    return {"out": acc >= thr}, {"acc": acc}


def _eval_debounce(blk, inp, st, ctx):
    in_v = _b(inp.get("in"))
    ms = int(blk["params"].get("ms", 50))
    last_raw = st.get("last_raw", in_v)
    stable_since = st.get("stable_since", 0.0)
    stable_val = st.get("stable_val", in_v)
    if in_v == last_raw:
        stable_since += ctx["dt"] * 1000
        if stable_since >= ms:
            stable_val = in_v
    else:
        stable_since = 0.0
    return {"out": stable_val}, {"last_raw": in_v, "stable_since": stable_since, "stable_val": stable_val}


def _eval_test_in(blk, inp, st, ctx):
    idx = int(blk["params"].get("index", 0))
    bits = ctx.get("test_switches", 0)
    return {"out": bool(bits & (1 << idx))}, st


def _eval_ds18b20(blk, inp, st, ctx):
    sid = str(blk["params"].get("sensor_id", "auto"))
    thr = int(blk["params"].get("threshold_c", 25))
    above = bool(int(blk["params"].get("above", 1)))
    values = ctx.get("ds18b20", {})
    if sid == "auto" and values:
        sid = next(iter(values))
    temp_c = values.get(sid)
    if temp_c is None:
        return {"out": False, "value": 0}, st
    out = (temp_c >= thr) if above else (temp_c <= thr)
    return {"out": out, "value": int(temp_c * 100)}, st


def _eval_gpio_in(blk, inp, st, ctx):
    pin = int(blk["params"].get("pin", 17))
    pullup = bool(int(blk["params"].get("pullup", 1)))
    gpio_inputs = ctx.get("gpio_inputs", {})
    requested = ctx.setdefault("gpio_input_pins", {})
    requested[pin] = pullup
    return {"out": bool(gpio_inputs.get(pin, False))}, st


def _eval_gpio_out(blk, inp, st, ctx):
    pin = int(blk["params"].get("pin", 27))
    val = _b(inp.get("in"))
    target = ctx.setdefault("gpio_outputs_target", {})
    target[pin] = val
    return {}, st


def _eval_pattern_start(blk, inp, st, ctx):
    trig = _b(inp.get("trig"))
    last_trig = st.get("last_trig", False)
    name = str(blk["params"].get("name", ""))
    pattern_running = ctx.get("pattern_running", False)
    pattern_current = ctx.get("pattern_current", "")
    if trig and not last_trig and name:
        ctx.setdefault("pattern_start_requests", []).append(name)
    running = pattern_running and pattern_current == name
    return {"running": running}, {"last_trig": trig}


_EVAL = {
    "input": _eval_input, "output": _eval_output,
    "const_high": _eval_const_high, "const_low": _eval_const_low,
    "and": _eval_and, "or": _eval_or, "nand": _eval_nand, "nor": _eval_nor,
    "xor": _eval_xor, "not": _eval_not,
    "ton": _eval_ton, "tof": _eval_tof, "tp": _eval_tp,
    "stairwell": _eval_stairwell, "blinker": _eval_blinker,
    "counter": _eval_counter, "marker": _eval_marker, "rs_ff": _eval_rs_ff,
    "edge_rise": _eval_edge_rise, "edge_fall": _eval_edge_fall,
    "schedule": _eval_schedule,
    "d_ff": _eval_d_ff, "jk_ff": _eval_jk_ff, "shift_reg": _eval_shift_reg,
    "hour_meter": _eval_hour_meter,
    "debounce": _eval_debounce, "test_in": _eval_test_in,
    "ds18b20": _eval_ds18b20,
    "gpio_in": _eval_gpio_in, "gpio_out": _eval_gpio_out,
    "pattern_start": _eval_pattern_start,
}


# ----------------------------------------------------------------------------
# Graph helpers
# ----------------------------------------------------------------------------

def _toposort(blocks: dict, connections: list) -> tuple[list[str], set[tuple]]:
    """DFS-based topo sort. Returns (order, back_edges).
    back_edges is a set of (target_block, target_port, source_block, source_port).
    """
    succ: dict[str, list[tuple[str, str, str]]] = {bid: [] for bid in blocks}
    for c in connections:
        fb, fp = c["from"]
        tb, tp = c["to"]
        if fb in succ and tb in succ:
            succ[fb].append((tb, tp, fp))

    WHITE, GRAY, BLACK = 0, 1, 2
    color = {bid: WHITE for bid in succ}
    order: list[str] = []
    back: set[tuple] = set()

    # Iterative DFS to avoid recursion limits
    for root in list(color.keys()):
        if color[root] != WHITE:
            continue
        stack: list[tuple[str, int]] = [(root, 0)]
        while stack:
            node, idx = stack[-1]
            if idx == 0:
                color[node] = GRAY
            edges = succ[node]
            if idx < len(edges):
                stack[-1] = (node, idx + 1)
                tgt, tport, fport = edges[idx]
                if color[tgt] == WHITE:
                    stack.append((tgt, 0))
                elif color[tgt] == GRAY:
                    back.add((tgt, tport, node, fport))
                # BLACK: skip
            else:
                color[node] = BLACK
                order.append(node)
                stack.pop()

    order.reverse()
    return order, back


# ----------------------------------------------------------------------------
# Engine
# ----------------------------------------------------------------------------

class Engine:
    """Scan-cycle engine. Thread-safe."""

    TICK_S = 0.05

    def __init__(self, piface, on_status=None, on_outputs=None, on_block_state=None,
                 gpio_provider=None, ds18b20_provider=None, pattern_provider=None):
        self._pf = piface
        self._on_status = on_status              # cb(running: bool, name: str | None, error: str | None)
        self._on_outputs = on_outputs            # cb(outputs_byte: int, managed_byte: int)
        self._on_block_state = on_block_state    # cb(states: dict[block_id, dict])
        self._gpio = gpio_provider               # object with .read(pin, pullup) and .write(pin, val)
        self._ds18 = ds18b20_provider            # object with .read_all() -> dict[sensor_id, temp_c]
        self._pattern = pattern_provider         # object with .start(name), .is_running -> bool, .current -> str

        self._program: dict | None = None
        self._block_state: dict[str, dict] = {}
        self._last_outputs: dict[str, dict] = {}
        self._managed: int = 0
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._lock = threading.RLock()
        self._running = False
        self._last_tick: float | None = None
        self._cycle = 0
        self._block_states_for_ui: dict[str, dict] = {}
        self._test_switches: int = 0   # 8-bit virtual switches set by UI

    # -- public state queries --
    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def program_name(self) -> str | None:
        with self._lock:
            return self._program["name"] if self._program else None

    @property
    def managed_mask(self) -> int:
        """Which output pins are currently locked because the program drives them."""
        return self._managed if self._running else 0

    def snapshot_block_states(self) -> dict[str, dict]:
        with self._lock:
            return dict(self._block_states_for_ui)

    def set_test_switch(self, idx: int, on: bool) -> int:
        with self._lock:
            if 0 <= idx <= 7:
                if on:
                    self._test_switches |= (1 << idx)
                else:
                    self._test_switches &= ~(1 << idx) & 0xFF
            return self._test_switches

    def set_test_switches(self, value: int) -> int:
        with self._lock:
            self._test_switches = value & 0xFF
            return self._test_switches

    @property
    def test_switches(self) -> int:
        return self._test_switches

    # -- control --
    def load(self, program: dict) -> None:
        with self._lock:
            self._program = program
            self._block_state.clear()
            self._last_outputs.clear()
            self._block_states_for_ui.clear()
            # Pre-compute managed mask for status display while idle
            self._managed = self._compute_managed_mask(program)

    @staticmethod
    def _compute_managed_mask(program: dict) -> int:
        m = 0
        for b in program.get("blocks", []):
            if b.get("type") == "output":
                try:
                    pin = int(b.get("params", {}).get("pin", 0))
                    if 0 <= pin <= 7:
                        m |= (1 << pin)
                except (TypeError, ValueError):
                    pass
        return m

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            if not self._program:
                raise RuntimeError("Kein Programm geladen")
            self._stop_evt.clear()
            self._block_state.clear()
            self._last_outputs.clear()
            self._cycle = 0
            self._last_tick = time.monotonic()
            self._running = True

        self._thread = threading.Thread(target=self._loop, name="logic-engine", daemon=True)
        self._thread.start()
        if self._on_status:
            self._on_status(True, self.program_name, None)
        log.info("logic engine started (%s)", self.program_name)

    def stop(self, error: str | None = None) -> None:
        with self._lock:
            if not self._running:
                if error and self._on_status:
                    self._on_status(False, None, error)
                return
            self._stop_evt.set()
            self._running = False

        t = self._thread
        self._thread = None
        if t is not None:
            t.join(timeout=2)
        log.info("logic engine stopped%s", f": {error}" if error else "")
        if self._on_status:
            self._on_status(False, self.program_name, error)

    # -- internals --
    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            start = time.monotonic()
            try:
                self._tick()
            except Exception as e:
                log.exception("engine tick failed")
                self.stop(error=str(e))
                return
            elapsed = time.monotonic() - start
            self._stop_evt.wait(max(0.0, self.TICK_S - elapsed))

    def _tick(self) -> None:
        with self._lock:
            program = self._program
            if not program:
                return
            now = time.monotonic()
            dt = now - (self._last_tick or now)
            self._last_tick = now
            self._cycle += 1

            blocks = {b["id"]: b for b in program.get("blocks", [])}
            connections = program.get("connections", [])

            # Build incoming-edge lookup
            incoming: dict[str, dict[str, tuple[str, str]]] = {bid: {} for bid in blocks}
            for c in connections:
                fb, fp = c["from"]
                tb, tp = c["to"]
                if tb in blocks and fb in blocks:
                    incoming[tb][tp] = (fb, fp)

            topo, back_edges = _toposort(blocks, connections)

            # Gather pre-eval values
            gpio_inputs = {}
            if self._gpio:
                # Discover which pins are referenced for input
                for blk in blocks.values():
                    if blk.get("type") == "gpio_in":
                        try:
                            pin = int(blk.get("params", {}).get("pin", 17))
                            pullup = bool(int(blk.get("params", {}).get("pullup", 1)))
                            gpio_inputs[pin] = self._gpio.read(pin, pullup)
                        except Exception:
                            log.exception("gpio read failed")

            ds18_values = {}
            if self._ds18:
                try:
                    ds18_values = self._ds18.read_all()
                except Exception:
                    log.exception("ds18b20 read failed")

            pattern_running = False
            pattern_current = ""
            if self._pattern:
                try:
                    pattern_running = bool(self._pattern.is_running)
                    pattern_current = str(self._pattern.current or "")
                except Exception:
                    pass

            ctx = {
                "piface_inputs": self._pf.read_inputs(),
                "target": 0,
                "managed": 0,
                "dt": dt,
                "cycle": self._cycle,
                "wall_now": time.time(),
                "test_switches": self._test_switches,
                "gpio_inputs": gpio_inputs,
                "ds18b20": ds18_values,
                "pattern_running": pattern_running,
                "pattern_current": pattern_current,
            }

            current_outputs: dict[str, dict] = {}
            ui_state: dict[str, dict] = {}

            for bid in topo:
                blk = blocks[bid]
                defn = BLOCK_DEFS.get(blk["type"])
                if not defn:
                    current_outputs[bid] = {}
                    continue
                # Resolve inputs
                in_vals: dict[str, bool | None] = {}
                for port in defn["inputs"]:
                    src = incoming[bid].get(port)
                    if src is None:
                        in_vals[port] = None
                    else:
                        fb, fp = src
                        if (bid, port, fb, fp) in back_edges:
                            in_vals[port] = self._last_outputs.get(fb, {}).get(fp, False)
                        else:
                            in_vals[port] = current_outputs.get(fb, {}).get(fp, False)

                fn = _EVAL.get(blk["type"])
                if fn is None:
                    current_outputs[bid] = {}
                    continue
                state = self._block_state.get(bid, {})
                outs, new_state = fn(blk, in_vals, state, ctx)
                self._block_state[bid] = new_state
                current_outputs[bid] = outs
                ui_state[bid] = {
                    "in": {k: (None if v is None else bool(v)) for k, v in in_vals.items()},
                    "out": {k: (bool(v) if not isinstance(v, int) or isinstance(v, bool) else v)
                            for k, v in outs.items()},
                }

            self._last_outputs = current_outputs
            self._managed = ctx["managed"]
            self._block_states_for_ui = ui_state

            # Write managed pins atomically
            current_pf = self._pf.get_outputs()
            target = ctx["target"] & ctx["managed"]
            new_pf = (current_pf & ~ctx["managed"]) | target
            if new_pf != current_pf:
                self._pf.set_outputs(new_pf)
                if self._on_outputs:
                    self._on_outputs(new_pf, ctx["managed"])

            # Process side-effects
            for pin, val in ctx.get("gpio_outputs_target", {}).items():
                if self._gpio:
                    try:
                        self._gpio.write(pin, bool(val))
                    except Exception:
                        log.exception("gpio write failed")
            for pattern_name in ctx.get("pattern_start_requests", []):
                if self._pattern:
                    try:
                        self._pattern.start(pattern_name)
                    except Exception:
                        log.exception("pattern start failed")

            # Push UI-state every few cycles (every 200 ms)
            if self._on_block_state and (self._cycle % 4 == 0):
                self._on_block_state(ui_state)


# ----------------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------------

def validate_program(program: dict) -> list[str]:
    """Return list of human-readable error strings; empty = valid."""
    errs: list[str] = []
    if not isinstance(program, dict):
        return ["Programm ist kein Objekt"]
    blocks = program.get("blocks", [])
    conns = program.get("connections", [])
    if not isinstance(blocks, list):
        errs.append("blocks ist keine Liste")
        return errs
    ids: set[str] = set()
    for b in blocks:
        if not isinstance(b, dict):
            errs.append("Block ist kein Objekt")
            continue
        bid = b.get("id")
        t = b.get("type")
        if not bid or not isinstance(bid, str):
            errs.append(f"Block ohne id: {b!r}")
            continue
        if bid in ids:
            errs.append(f"Doppelte Block-ID: {bid}")
        ids.add(bid)
        if t not in BLOCK_DEFS:
            errs.append(f"Unbekannter Block-Typ '{t}' (Block {bid})")
    for c in conns or []:
        if not isinstance(c, dict):
            errs.append("Verbindung ist kein Objekt")
            continue
        fr, to = c.get("from"), c.get("to")
        if not (isinstance(fr, list) and len(fr) == 2 and isinstance(to, list) and len(to) == 2):
            errs.append(f"Ungültige Verbindung: {c!r}")
            continue
        if fr[0] not in ids:
            errs.append(f"Verbindung Quelle '{fr[0]}' existiert nicht")
        if to[0] not in ids:
            errs.append(f"Verbindung Ziel '{to[0]}' existiert nicht")
    return errs
