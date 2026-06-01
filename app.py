"""PiFace Digital 2 web control app.

Flask + Flask-SocketIO. One background thread polls inputs at 50 ms and pushes
deltas over WebSocket. Pattern playback runs in a second thread that can be
stopped via an Event.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import io
import subprocess
import zipfile
from functools import wraps

from flask import Flask, Response, abort, jsonify, render_template, request, send_file
from flask_socketio import SocketIO

from piface import PiFace
import logic
import hardware

BASE_DIR = Path(__file__).resolve().parent
PATTERNS_FILE = BASE_DIR / "patterns.json"
PROGRAMS_FILE = BASE_DIR / "programs.json"
TRIGGERS_FILE = BASE_DIR / "triggers.json"
WEBHOOKS_FILE = BASE_DIR / "webhooks.json"
STATS_FILE = BASE_DIR / "stats.json"
SETTINGS_FILE = BASE_DIR / "settings.json"
EVENTS_FILE = BASE_DIR / "events.log"
POLL_INTERVAL_S = 0.05
EVENT_RING_SIZE = 200
STATS_SAVE_INTERVAL_S = 30.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("piface-app")

app = Flask(__name__)
# Override with PIFACE_SECRET_KEY when exposing the app beyond the local LAN.
app.config["SECRET_KEY"] = os.environ.get("PIFACE_SECRET_KEY", "piface-local-only")
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

pf = PiFace()
events: deque[dict] = deque(maxlen=EVENT_RING_SIZE)

# Pattern player state
_player_thread: threading.Thread | None = None
_player_stop = threading.Event()
_player_lock = threading.Lock()
_player_current: dict = {"running": False, "name": None, "step": 0}

# Logic engine -- created lower after callbacks are defined
_engine: logic.Engine | None = None

# Hardware providers (created in main())
_gpio_provider: hardware.GpioProvider | None = None
_ds18b20_provider: hardware.DS18B20Provider | None = None

# Test switches (8 virtual inputs the user can flip in the UI)
_test_switches: int = 0

# Statistics: per-output toggle count and accumulated on-time
_stats = {
    "output_toggles": [0] * 8,
    "output_on_seconds": [0.0] * 8,
    "input_changes": [0] * 8,
    "engine_starts": 0,
    "started_at": None,  # ISO timestamp
}
_stats_last_save = 0.0
_stats_last_output_byte = 0x00
_stats_last_tick = None

# Live signal history for oscilloscope (1 sample per ~100 ms, 30 s = 300 samples)
_scope_history: deque[dict] = deque(maxlen=300)
_scope_last_sample = 0.0

# Webhook URLs
_webhooks: list[str] = []

# Pattern triggers
_pattern_triggers: list[dict] = []  # [{name, mask, value}, ...]

# Settings (read-only, MQTT, git config)
_settings: dict = {}


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------

def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        log.exception("%s unreadable", path.name)
        return default


def _write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _load_patterns() -> dict:
    if not PATTERNS_FILE.exists():
        return _default_patterns()
    try:
        return json.loads(PATTERNS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        log.exception("patterns.json unreadable, falling back to defaults")
        return _default_patterns()


def _save_patterns(data: dict) -> None:
    PATTERNS_FILE.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _load_programs() -> dict:
    return _read_json(PROGRAMS_FILE, {})


def _save_programs(data: dict) -> None:
    _write_json(PROGRAMS_FILE, data)
    _maybe_git_push("programs.json")


def _load_settings() -> dict:
    return _read_json(SETTINGS_FILE, {
        "auth_enabled": False,
        "auth_user": "dirk",
        "auth_password": "",         # set to enable
        "viewer_password": "",       # if set, this password only allows GET/view
        "mqtt": {
            "enabled": False,
            "host": "192.168.254.105",
            "port": 1883,
            "user": "",
            "password": "",
            "topic_prefix": "piface",
            "ha_discovery": True,
        },
        "git_autopush": {
            "enabled": False,
            "remote": "",            # e.g. git@codeberg.org:ScDirk/piface-data.git
            "branch": "main",
        },
    })


def _save_settings(s: dict) -> None:
    _write_json(SETTINGS_FILE, s)


def _load_stats() -> dict:
    fallback = {
        "output_toggles": [0] * 8,
        "output_on_seconds": [0.0] * 8,
        "input_changes": [0] * 8,
        "engine_starts": 0,
        "started_at": None,
    }
    data = _read_json(STATS_FILE, fallback)
    for k, v in fallback.items():
        data.setdefault(k, v)
    return data


def _save_stats(force: bool = False) -> None:
    global _stats_last_save
    now = time.monotonic()
    if not force and now - _stats_last_save < STATS_SAVE_INTERVAL_S:
        return
    try:
        _write_json(STATS_FILE, _stats)
        _stats_last_save = now
    except Exception:
        log.exception("stats save failed")


def _load_webhooks() -> list:
    return _read_json(WEBHOOKS_FILE, [])


def _save_webhooks(lst: list) -> None:
    _write_json(WEBHOOKS_FILE, lst)


def _load_triggers() -> list:
    return _read_json(TRIGGERS_FILE, [])


def _save_triggers(lst: list) -> None:
    _write_json(TRIGGERS_FILE, lst)


# ---------------------------------------------------------------------------
# Stats helpers
# ---------------------------------------------------------------------------

def _stats_record_toggle(pin: int) -> None:
    if 0 <= pin <= 7:
        _stats["output_toggles"][pin] += 1


def _stats_record_input_change(pin: int) -> None:
    if 0 <= pin <= 7:
        _stats["input_changes"][pin] += 1


def _stats_update_runtime(new_outputs_byte: int) -> None:
    """Accumulate per-output on-time when the output byte changes."""
    global _stats_last_output_byte, _stats_last_tick
    now = time.monotonic()
    if _stats_last_tick is not None:
        dt = now - _stats_last_tick
        for i in range(8):
            if _stats_last_output_byte & (1 << i):
                _stats["output_on_seconds"][i] += dt
    _stats_last_tick = now
    _stats_last_output_byte = new_outputs_byte


# ---------------------------------------------------------------------------
# Git auto-push
# ---------------------------------------------------------------------------

def _maybe_git_push(changed_file: str) -> None:
    cfg = (_settings.get("git_autopush") or {})
    if not cfg.get("enabled"):
        return
    try:
        if not (BASE_DIR / ".git").exists():
            log.warning("git_autopush enabled but %s/.git missing", BASE_DIR)
            return
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        subprocess.run(["git", "add", changed_file], cwd=BASE_DIR, env=env,
                       check=False, timeout=10)
        subprocess.run(["git", "commit", "-m", f"update {changed_file}"],
                       cwd=BASE_DIR, env=env, check=False, timeout=10)
        subprocess.run(["git", "push", "origin",
                        cfg.get("branch", "main")],
                       cwd=BASE_DIR, env=env, check=False, timeout=20)
    except Exception:
        log.exception("git auto-push failed")


# ---------------------------------------------------------------------------
# Webhook fan-out
# ---------------------------------------------------------------------------

def _send_webhooks(event: dict) -> None:
    if not _webhooks:
        return
    import urllib.request, urllib.error
    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
    for url in list(_webhooks):
        try:
            req = urllib.request.Request(
                url, data=body, method="POST",
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=3).read()
        except Exception as e:
            log.warning("webhook to %s failed: %s", url, e)


# ---------------------------------------------------------------------------
# Pattern triggers
# ---------------------------------------------------------------------------

def _evaluate_pattern_triggers(input_byte: int) -> None:
    """Fire patterns whose input condition matches now.

    Each trigger: {name, mask (byte), value (byte), edge (bool)}.
    If edge=True, only fires on transition into matching state.
    """
    for trig in _pattern_triggers:
        try:
            mask = int(trig.get("mask", 0)) & 0xFF
            val = int(trig.get("value", 0)) & 0xFF
            name = str(trig.get("name", ""))
            edge = bool(trig.get("edge", True))
            if not mask or not name:
                continue
            matches_now = (input_byte & mask) == (val & mask)
            last = trig.get("_last_match", False)
            fired = matches_now and (not edge or not last)
            trig["_last_match"] = matches_now
            if fired and name in _load_patterns():
                _start_pattern_by_name(name)
        except Exception:
            log.exception("trigger eval failed: %s", trig)


def _default_patterns() -> dict:
    return {
        "Lauflicht": [{"outputs": 1 << i, "delay_ms": 120} for i in range(8)]
        + [{"outputs": 1 << i, "delay_ms": 120} for i in range(6, 0, -1)],
        "Blinken alle": [
            {"outputs": 0xFF, "delay_ms": 400},
            {"outputs": 0x00, "delay_ms": 400},
        ],
        "Relais wechseln": [
            {"outputs": 0b01, "delay_ms": 700},
            {"outputs": 0b10, "delay_ms": 700},
        ],
        "KITT": [
            {"outputs": 0b00000001, "delay_ms": 80},
            {"outputs": 0b00000011, "delay_ms": 80},
            {"outputs": 0b00000111, "delay_ms": 80},
            {"outputs": 0b00001110, "delay_ms": 80},
            {"outputs": 0b00011100, "delay_ms": 80},
            {"outputs": 0b00111000, "delay_ms": 80},
            {"outputs": 0b01110000, "delay_ms": 80},
            {"outputs": 0b11100000, "delay_ms": 80},
            {"outputs": 0b11000000, "delay_ms": 80},
            {"outputs": 0b10000000, "delay_ms": 80},
            {"outputs": 0b11000000, "delay_ms": 80},
            {"outputs": 0b11100000, "delay_ms": 80},
            {"outputs": 0b01110000, "delay_ms": 80},
            {"outputs": 0b00111000, "delay_ms": 80},
            {"outputs": 0b00011100, "delay_ms": 80},
            {"outputs": 0b00001110, "delay_ms": 80},
            {"outputs": 0b00000111, "delay_ms": 80},
            {"outputs": 0b00000011, "delay_ms": 80},
        ],
    }


def _record_event(kind: str, **payload) -> dict:
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "kind": kind,
        **payload,
    }
    events.appendleft(entry)
    try:
        with EVENTS_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("event-log write failed")
    return entry


def _broadcast_state() -> None:
    socketio.emit(
        "state",
        {
            "outputs": pf.get_outputs(),
            "inputs": pf.read_inputs(),
            "player": _player_current,
            "events": list(events)[:50],
            "engine": {
                "running": _engine.is_running if _engine else False,
                "program_name": _engine.program_name if _engine else None,
                "managed_mask": _engine.managed_mask if _engine else 0,
            },
        },
    )


def _on_engine_status(running: bool, name: str | None, error: str | None) -> None:
    payload = {"running": running, "program_name": name, "error": error,
               "managed_mask": _engine.managed_mask if _engine else 0}
    socketio.emit("engine_status", payload)
    _record_event("engine_status", running=running, name=name, error=error)
    if running:
        _stats["engine_starts"] = _stats.get("engine_starts", 0) + 1
        _stats["started_at"] = datetime.now().isoformat(timespec="seconds")
        _save_stats(force=True)


def _on_engine_outputs(outputs_byte: int, managed_byte: int) -> None:
    socketio.emit("outputs", {"value": outputs_byte})


def _on_engine_block_states(states: dict) -> None:
    socketio.emit("engine_block_states", states)


# ---------------------------------------------------------------------------
# Pattern provider for the logic engine
# ---------------------------------------------------------------------------

class _PatternProvider:
    @property
    def is_running(self) -> bool:
        return _player_current.get("running", False)

    @property
    def current(self) -> str:
        return _player_current.get("name") or ""

    def start(self, name: str) -> None:
        if not name:
            return
        if self.is_running and self.current == name:
            return
        _start_pattern_by_name(name)


# ---------------------------------------------------------------------------
# MQTT bridge (optional, gracefully degrades if paho not installed)
# ---------------------------------------------------------------------------

class _MqttBridge:
    def __init__(self):
        self._cli = None
        self._enabled = False
        self._prefix = "piface"
        self._cfg: dict = {}

    def configure(self, cfg: dict) -> None:
        self._cfg = cfg or {}
        self._enabled = bool(self._cfg.get("enabled"))
        if not self._enabled:
            self.stop()
            return
        try:
            import paho.mqtt.client as mqtt  # noqa: F401
        except ImportError:
            log.warning("paho-mqtt not installed -- MQTT disabled")
            self._enabled = False
            return
        self._prefix = self._cfg.get("topic_prefix", "piface")
        self.start()

    def start(self) -> None:
        if not self._enabled:
            return
        try:
            import paho.mqtt.client as mqtt
            self._cli = mqtt.Client(client_id="piface-app")
            if self._cfg.get("user"):
                self._cli.username_pw_set(self._cfg.get("user"),
                                          self._cfg.get("password") or "")
            self._cli.on_message = self._on_message
            self._cli.connect_async(self._cfg.get("host", "127.0.0.1"),
                                    int(self._cfg.get("port", 1883)), 60)
            self._cli.loop_start()
            # Subscribe to cmd topics
            self._cli.subscribe(f"{self._prefix}/cmd/output/+/set", qos=0)
            self._cli.subscribe(f"{self._prefix}/cmd/pattern/play", qos=0)
            log.info("MQTT bridge started to %s:%s", self._cfg.get("host"),
                     self._cfg.get("port"))
            if self._cfg.get("ha_discovery"):
                self._announce_ha_discovery()
        except Exception:
            log.exception("MQTT start failed")
            self._cli = None

    def stop(self) -> None:
        if self._cli:
            try:
                self._cli.loop_stop()
                self._cli.disconnect()
            except Exception:
                pass
            self._cli = None

    def _on_message(self, client, userdata, msg) -> None:
        try:
            topic = msg.topic
            payload = msg.payload.decode("utf-8").strip().lower()
            if topic.startswith(f"{self._prefix}/cmd/output/") and topic.endswith("/set"):
                # e.g. piface/cmd/output/3/set  payload "on" or "off"
                parts = topic.split("/")
                pin = int(parts[-2])
                want_on = payload in ("on", "1", "true")
                if 0 <= pin <= 7 and not _pin_locked_by_engine(pin):
                    new_val = pf.set_output(pin, want_on)
                    _stats_record_toggle(pin)
                    socketio.emit("outputs", {"value": new_val})
                    self.publish_output(pin, want_on)
            elif topic == f"{self._prefix}/cmd/pattern/play":
                name = msg.payload.decode("utf-8").strip()
                if name:
                    _start_pattern_by_name(name)
        except Exception:
            log.exception("MQTT message handler failed")

    def publish_input(self, pin: int, on: bool) -> None:
        if not self._cli:
            return
        try:
            self._cli.publish(f"{self._prefix}/input/{pin}",
                              "on" if on else "off", retain=True)
        except Exception:
            log.exception("MQTT publish failed")

    def publish_output(self, pin: int, on: bool) -> None:
        if not self._cli:
            return
        try:
            self._cli.publish(f"{self._prefix}/output/{pin}",
                              "on" if on else "off", retain=True)
        except Exception:
            log.exception("MQTT publish failed")

    def publish_output_byte(self, value: int) -> None:
        if not self._cli:
            return
        for i in range(8):
            self.publish_output(i, bool(value & (1 << i)))

    def _announce_ha_discovery(self) -> None:
        if not self._cli:
            return
        ha_prefix = "homeassistant"
        device = {
            "identifiers": ["piface-pi"],
            "name": "PiFace Digital 2",
            "model": "PiFace Digital 2",
            "manufacturer": "Custom Pi App",
        }
        for i in range(8):
            kind = "Relais" if i < 2 else "Output"
            switch_cfg = {
                "name": f"PiFace {kind} {i}",
                "unique_id": f"piface_output_{i}",
                "command_topic": f"{self._prefix}/cmd/output/{i}/set",
                "state_topic": f"{self._prefix}/output/{i}",
                "payload_on": "on",
                "payload_off": "off",
                "device": device,
            }
            self._cli.publish(
                f"{ha_prefix}/switch/piface_output_{i}/config",
                json.dumps(switch_cfg), retain=True)
        for i in range(8):
            kind = "Switch" if i < 4 else "Input"
            sensor_cfg = {
                "name": f"PiFace {kind} {i}",
                "unique_id": f"piface_input_{i}",
                "state_topic": f"{self._prefix}/input/{i}",
                "payload_on": "on",
                "payload_off": "off",
                "device_class": "power",
                "device": device,
            }
            self._cli.publish(
                f"{ha_prefix}/binary_sensor/piface_input_{i}/config",
                json.dumps(sensor_cfg), retain=True)


_mqtt = _MqttBridge()


def _publish_mqtt_input(pin: int, on: bool) -> None:
    _mqtt.publish_input(pin, on)


def _publish_mqtt_output(value: int) -> None:
    _mqtt.publish_output_byte(value)


def _start_pattern_by_name(name: str) -> None:
    """Start named pattern. Used by both manual UI and logic-engine actions."""
    global _player_thread
    patterns = _load_patterns()
    if name not in patterns:
        return
    with _player_lock:
        _stop_player_locked()
        _player_stop.clear()
        steps = patterns[name]
        _player_thread = socketio.start_background_task(_play_pattern, name, steps)
        _record_event("pattern_start", name=name, steps=len(steps))


def _input_poll_loop() -> None:
    global _scope_last_sample
    last = pf.read_inputs()
    log.info("input poll thread started (initial=%s)", format(last, "#010b"))
    while True:
        socketio.sleep(POLL_INTERVAL_S)
        try:
            current = pf.read_inputs()
        except OSError:
            log.exception("SPI read failed")
            continue

        # Per-cycle: oscilloscope sample (~10 Hz)
        now = time.monotonic()
        if now - _scope_last_sample >= 0.1:
            _scope_history.append({
                "t": time.time(),
                "in": current,
                "out": pf.get_outputs(),
            })
            _scope_last_sample = now

        # Stats: per-tick on-time accumulation
        _stats_update_runtime(pf.get_outputs())
        _save_stats()

        if current != last:
            changed = current ^ last
            for i in range(8):
                if changed & (1 << i):
                    is_on = bool(current & (1 << i))
                    _stats_record_input_change(i)
                    entry = _record_event("input", index=i, value=int(is_on))
                    socketio.emit("event", entry)
                    _publish_mqtt_input(i, is_on)
                    # Send webhooks (in worker -- input poll loop must stay fast)
                    socketio.start_background_task(_send_webhooks, dict(entry))
            socketio.emit("inputs", {"value": current})
            _evaluate_pattern_triggers(current)
            last = current


def _stop_player_locked() -> None:
    global _player_thread
    _player_stop.set()
    t = _player_thread
    _player_thread = None
    if t is not None:
        t.join(timeout=2.0)
    _player_current.update(running=False, name=None, step=0)


def _play_pattern(name: str, steps: list[dict]) -> None:
    log.info("pattern '%s' start (%d steps)", name, len(steps))
    _player_current.update(running=True, name=name, step=0)
    socketio.emit("player", dict(_player_current))
    try:
        while not _player_stop.is_set():
            for idx, step in enumerate(steps):
                if _player_stop.is_set():
                    break
                outputs = int(step.get("outputs", 0)) & 0xFF
                delay = max(10, int(step.get("delay_ms", 200))) / 1000.0
                pf.set_outputs(outputs)
                _player_current["step"] = idx
                socketio.emit("outputs", {"value": outputs})
                socketio.emit("player", dict(_player_current))
                # split delay so stop reacts fast
                slept = 0.0
                while slept < delay and not _player_stop.is_set():
                    chunk = min(0.05, delay - slept)
                    socketio.sleep(chunk)
                    slept += chunk
    finally:
        _player_current.update(running=False, name=None, step=0)
        socketio.emit("player", dict(_player_current))
        log.info("pattern '%s' stopped", name)


# --- HTTP routes ---

_ws_sid_roles: dict[str, str] = {}  # sid -> "admin" | "viewer"


def _check_basic_auth() -> str | None:
    """Validate HTTP Basic Auth.

    Returns the role ('admin' | 'viewer') or None if auth fails.
    When auth is disabled, returns 'admin' for all callers.
    """
    if not _settings.get("auth_enabled"):
        return "admin"
    auth = request.authorization
    if not auth:
        return None
    user = _settings.get("auth_user", "dirk")
    admin_pw = _settings.get("auth_password", "")
    viewer_pw = _settings.get("viewer_password", "")
    if auth.username == user and admin_pw and auth.password == admin_pw:
        return "admin"
    if auth.username == user and viewer_pw and auth.password == viewer_pw:
        return "viewer"
    return None


@app.before_request
def _require_auth():
    # static and favicon stay public
    if request.path.startswith("/static/") or request.path in ("/favicon.svg",):
        return None
    if not _settings.get("auth_enabled"):
        return None
    role = _check_basic_auth()
    if role is None:
        return Response("Authentication required", 401,
                        {"WWW-Authenticate": 'Basic realm="PiFace"'})
    request.role = role  # consumed by REST writes


def _require_admin_role() -> bool:
    if not _settings.get("auth_enabled"):
        return True
    return getattr(request, "role", "admin") == "admin"


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/patterns", methods=["GET"])
def http_patterns():
    return jsonify(_load_patterns())


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------

@app.route("/api/state", methods=["GET"])
def api_state():
    return jsonify({
        "outputs": pf.get_outputs(),
        "inputs": pf.read_inputs(),
        "engine": {
            "running": _engine.is_running if _engine else False,
            "program_name": _engine.program_name if _engine else None,
            "managed_mask": _engine.managed_mask if _engine else 0,
        },
        "player": _player_current,
        "test_switches": _engine.test_switches if _engine else 0,
    })


@app.route("/api/outputs", methods=["GET"])
def api_outputs():
    return jsonify({"value": pf.get_outputs()})


@app.route("/api/outputs/<int:pin>", methods=["GET", "POST"])
def api_output_pin(pin: int):
    if not 0 <= pin <= 7:
        abort(404)
    if request.method == "POST":
        if not _require_admin_role():
            abort(403)
        if _pin_locked_by_engine(pin):
            return jsonify({"error": "locked by logic program"}), 409
        body = request.get_json(silent=True) or {}
        raw = request.values.get("value") or body.get("value") or body.get("state")
        if isinstance(raw, str):
            on = raw.strip().lower() in ("1", "on", "true", "yes")
        else:
            on = bool(raw)
        new_val = pf.set_output(pin, on)
        _stats_record_toggle(pin)
        _record_event("output_set", index=pin, value=int(on), outputs=new_val,
                      source="rest")
        socketio.emit("outputs", {"value": new_val})
        _publish_mqtt_output(new_val)
    is_on = bool(pf.get_outputs() & (1 << pin))
    return jsonify({"pin": pin, "value": int(is_on),
                    "state": "on" if is_on else "off",
                    "locked": _pin_locked_by_engine(pin)})


@app.route("/api/inputs", methods=["GET"])
def api_inputs():
    v = pf.read_inputs()
    return jsonify({"value": v, "bits": [bool(v & (1 << i)) for i in range(8)]})


@app.route("/api/programs", methods=["GET"])
def api_programs():
    return jsonify(_load_programs())


@app.route("/api/programs/<name>", methods=["GET", "POST", "DELETE"])
def api_program(name: str):
    progs = _load_programs()
    if request.method == "GET":
        if name not in progs:
            abort(404)
        return jsonify(progs[name])
    if not _require_admin_role():
        abort(403)
    if request.method == "DELETE":
        if name in progs:
            del progs[name]
            _save_programs(progs)
        return ("", 204)
    # POST
    program = request.get_json(silent=True) or {}
    program["name"] = name
    errs = logic.validate_program(program)
    if errs:
        return jsonify({"error": "; ".join(errs)}), 400
    progs[name] = program
    _save_programs(progs)
    return jsonify({"ok": True})


@app.route("/api/programs/<name>/run", methods=["POST"])
def api_run_program(name: str):
    if not _require_admin_role():
        abort(403)
    progs = _load_programs()
    if name not in progs:
        abort(404)
    if _engine.is_running:
        _engine.stop()
    _engine.load(progs[name])
    _engine.start()
    return ("", 204)


@app.route("/api/programs/stop", methods=["POST"])
def api_stop_program():
    if not _require_admin_role():
        abort(403)
    if _engine and _engine.is_running:
        _engine.stop()
    return ("", 204)


@app.route("/api/stats", methods=["GET", "DELETE"])
def api_stats():
    if request.method == "DELETE":
        if not _require_admin_role():
            abort(403)
        for k in ("output_toggles", "input_changes"):
            _stats[k] = [0] * 8
        _stats["output_on_seconds"] = [0.0] * 8
        _save_stats(force=True)
    return jsonify(_stats)


@app.route("/api/scope", methods=["GET"])
def api_scope():
    return jsonify(list(_scope_history))


@app.route("/api/backup", methods=["GET"])
def api_backup():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in (PATTERNS_FILE, PROGRAMS_FILE, TRIGGERS_FILE,
                  WEBHOOKS_FILE, STATS_FILE, SETTINGS_FILE):
            if p.exists():
                z.write(p, arcname=p.name)
        if EVENTS_FILE.exists():
            z.write(EVENTS_FILE, arcname=EVENTS_FILE.name)
    buf.seek(0)
    fname = f"piface-backup-{datetime.now():%Y%m%d-%H%M%S}.zip"
    return send_file(buf, mimetype="application/zip",
                     as_attachment=True, download_name=fname)


@app.route("/api/import", methods=["POST"])
def api_import_program():
    """Single-program JSON import. Body = program JSON object."""
    if not _require_admin_role():
        abort(403)
    program = request.get_json(silent=True) or {}
    name = str(program.get("name", "")).strip()
    if not name:
        return jsonify({"error": "name fehlt"}), 400
    errs = logic.validate_program(program)
    if errs:
        return jsonify({"error": "; ".join(errs)}), 400
    progs = _load_programs()
    progs[name] = program
    _save_programs(progs)
    return jsonify({"ok": True, "name": name})


@app.route("/api/webhooks", methods=["GET", "POST"])
def api_webhooks():
    global _webhooks
    if request.method == "POST":
        if not _require_admin_role():
            abort(403)
        body = request.get_json(silent=True) or {}
        _webhooks = body.get("urls", [])[:20]
        _save_webhooks(_webhooks)
    return jsonify({"urls": _webhooks})


@app.route("/api/triggers", methods=["GET", "POST"])
def api_triggers():
    global _pattern_triggers
    if request.method == "POST":
        if not _require_admin_role():
            abort(403)
        body = request.get_json(silent=True) or {}
        _pattern_triggers = body.get("triggers", [])[:20]
        _save_triggers(_pattern_triggers)
    return jsonify({"triggers": [
        {k: v for k, v in t.items() if not k.startswith("_")}
        for t in _pattern_triggers]})


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    global _settings
    if request.method == "POST":
        if not _require_admin_role():
            abort(403)
        body = request.get_json(silent=True) or {}
        # deep-merge
        for k, v in body.items():
            if isinstance(v, dict) and isinstance(_settings.get(k), dict):
                _settings[k].update(v)
            else:
                _settings[k] = v
        _save_settings(_settings)
        _mqtt.configure(_settings.get("mqtt", {}))
    safe = json.loads(json.dumps(_settings))
    # never leak passwords
    if "auth_password" in safe:
        safe["auth_password"] = bool(safe["auth_password"])
    if "viewer_password" in safe:
        safe["viewer_password"] = bool(safe["viewer_password"])
    mqtt_cfg = safe.get("mqtt", {})
    if "password" in mqtt_cfg:
        mqtt_cfg["password"] = bool(mqtt_cfg["password"])
    return jsonify(safe)


@app.route("/api/block-defs", methods=["GET"])
def api_block_defs():
    return jsonify(logic.BLOCK_DEFS)


# --- WebSocket events ---

@socketio.on("connect")
def on_connect():
    role = _check_basic_auth() if _settings.get("auth_enabled") else "admin"
    if role is None:
        log.info("client rejected (no auth): %s", request.sid)
        return False
    _ws_sid_roles[request.sid] = role
    log.info("client connected: %s (role=%s)", request.sid, role)
    _broadcast_state()
    socketio.emit("patterns", _load_patterns(), to=request.sid)
    socketio.emit("role", {"role": role}, to=request.sid)
    return True


@socketio.on("disconnect")
def on_disconnect():
    _ws_sid_roles.pop(request.sid, None)


@socketio.on("set_test_switch")
def on_set_test_switch(data):
    if _is_viewer_session():
        return _refuse_write("Nur-Anzeige-Modus")
    idx = int(data.get("index", -1))
    on = bool(data.get("on", False))
    if 0 <= idx <= 7 and _engine:
        new_byte = _engine.set_test_switch(idx, on)
        _record_event("test_switch", index=idx, value=int(on), byte=new_byte)
        socketio.emit("test_switches", {"value": new_byte})


@socketio.on("set_test_switches")
def on_set_test_switches(data):
    if _is_viewer_session():
        return _refuse_write("Nur-Anzeige-Modus")
    val = int(data.get("value", 0)) & 0xFF
    if _engine:
        _engine.set_test_switches(val)
        socketio.emit("test_switches", {"value": val})


@socketio.on("get_stats")
def on_get_stats(_data=None):
    socketio.emit("stats", _stats, to=request.sid)


@socketio.on("clear_stats")
def on_clear_stats(_data=None):
    if _is_viewer_session():
        return _refuse_write("Nur-Anzeige-Modus")
    for k in ("output_toggles", "input_changes"):
        _stats[k] = [0] * 8
    _stats["output_on_seconds"] = [0.0] * 8
    _save_stats(force=True)
    socketio.emit("stats", _stats)


@socketio.on("get_scope")
def on_get_scope(_data=None):
    socketio.emit("scope", list(_scope_history), to=request.sid)


@socketio.on("get_triggers")
def on_get_triggers(_data=None):
    socketio.emit("triggers", [
        {k: v for k, v in t.items() if not k.startswith("_")}
        for t in _pattern_triggers], to=request.sid)


@socketio.on("save_triggers")
def on_save_triggers(data):
    if _is_viewer_session():
        return _refuse_write("Nur-Anzeige-Modus")
    global _pattern_triggers
    _pattern_triggers = list(data.get("triggers", []))[:20]
    _save_triggers(_pattern_triggers)
    socketio.emit("triggers", [
        {k: v for k, v in t.items() if not k.startswith("_")}
        for t in _pattern_triggers])


def _pin_locked_by_engine(pin: int) -> bool:
    return bool(_engine and _engine.is_running and (_engine.managed_mask & (1 << pin)))


def _is_viewer_session() -> bool:
    """True if the current connection authenticated only as viewer (read-only)."""
    try:
        sid_role = _ws_sid_roles.get(request.sid)
        return sid_role == "viewer"
    except Exception:
        return False


def _refuse_write(reason: str) -> None:
    socketio.emit("error", {"message": reason}, to=request.sid)


@socketio.on("toggle_output")
def on_toggle(data):
    if _is_viewer_session():
        return _refuse_write("Nur-Anzeige-Modus -- Schalten nicht erlaubt")
    idx = int(data.get("index", -1))
    if 0 <= idx <= 7:
        if _pin_locked_by_engine(idx):
            return _refuse_write(f"Output {idx} ist durch Logik-Programm gesperrt")
        new_val = pf.toggle_output(idx)
        _stats_record_toggle(idx)
        _record_event("output_toggle", index=idx, outputs=new_val)
        socketio.emit("outputs", {"value": new_val})
        _publish_mqtt_output(new_val)


@socketio.on("set_output")
def on_set_output(data):
    if _is_viewer_session():
        return _refuse_write("Nur-Anzeige-Modus -- Schalten nicht erlaubt")
    idx = int(data.get("index", -1))
    on = bool(data.get("on", False))
    if 0 <= idx <= 7:
        if _pin_locked_by_engine(idx):
            return _refuse_write(f"Output {idx} ist durch Logik-Programm gesperrt")
        new_val = pf.set_output(idx, on)
        _stats_record_toggle(idx)
        _record_event("output_set", index=idx, value=int(on), outputs=new_val)
        socketio.emit("outputs", {"value": new_val})
        _publish_mqtt_output(new_val)


@socketio.on("set_all")
def on_set_all(data):
    if _is_viewer_session():
        return _refuse_write("Nur-Anzeige-Modus -- Schalten nicht erlaubt")
    val = int(data.get("value", 0)) & 0xFF
    if _engine and _engine.is_running:
        managed = _engine.managed_mask
        current = pf.get_outputs()
        val = (current & managed) | (val & ~managed)
    pf.set_outputs(val)
    _record_event("output_all", outputs=val)
    socketio.emit("outputs", {"value": val})
    _publish_mqtt_output(val)


@socketio.on("play_pattern")
def on_play_pattern(data):
    global _player_thread
    name = str(data.get("name", "")).strip()
    if not name:
        return
    patterns = _load_patterns()
    if name not in patterns:
        socketio.emit("error", {"message": f"Pattern '{name}' nicht gefunden"})
        return
    with _player_lock:
        _stop_player_locked()
        _player_stop.clear()
        steps = patterns[name]
        _player_thread = socketio.start_background_task(
            _play_pattern, name, steps
        )
        _record_event("pattern_start", name=name, steps=len(steps))


@socketio.on("stop_pattern")
def on_stop_pattern(_data=None):
    with _player_lock:
        _stop_player_locked()
        _record_event("pattern_stop")


@socketio.on("save_pattern")
def on_save_pattern(data):
    name = str(data.get("name", "")).strip()
    steps = data.get("steps") or []
    if not name or not isinstance(steps, list):
        socketio.emit("error", {"message": "Ungültige Pattern-Daten"})
        return
    cleaned = []
    for s in steps:
        try:
            cleaned.append(
                {
                    "outputs": int(s["outputs"]) & 0xFF,
                    "delay_ms": max(10, int(s["delay_ms"])),
                }
            )
        except (KeyError, TypeError, ValueError):
            socketio.emit("error", {"message": "Ungültiger Schritt"})
            return
    patterns = _load_patterns()
    patterns[name] = cleaned
    _save_patterns(patterns)
    _record_event("pattern_save", name=name, steps=len(cleaned))
    socketio.emit("patterns", patterns)


@socketio.on("delete_pattern")
def on_delete_pattern(data):
    name = str(data.get("name", "")).strip()
    patterns = _load_patterns()
    if name in patterns:
        del patterns[name]
        _save_patterns(patterns)
        _record_event("pattern_delete", name=name)
        socketio.emit("patterns", patterns)


@socketio.on("clear_events")
def on_clear_events(_data=None):
    events.clear()
    socketio.emit("events", [])


# --- Logic-engine WebSocket events ---

@socketio.on("get_block_defs")
def on_get_block_defs(_data=None):
    socketio.emit("block_defs", logic.BLOCK_DEFS, to=request.sid)


@socketio.on("list_programs")
def on_list_programs(_data=None):
    socketio.emit("programs", _load_programs(), to=request.sid)


@socketio.on("save_program")
def on_save_program(data):
    name = str(data.get("name", "")).strip()
    program = data.get("program") or {}
    if not name:
        socketio.emit("error", {"message": "Programm-Name fehlt"}, to=request.sid)
        return
    program["name"] = name
    errs = logic.validate_program(program)
    if errs:
        socketio.emit("error", {"message": "Ungültiges Programm: " + "; ".join(errs)},
                      to=request.sid)
        return
    progs = _load_programs()
    progs[name] = program
    _save_programs(progs)
    _record_event("program_save", name=name,
                  blocks=len(program.get("blocks", [])),
                  connections=len(program.get("connections", [])))
    socketio.emit("programs", progs)


@socketio.on("delete_program")
def on_delete_program(data):
    name = str(data.get("name", "")).strip()
    progs = _load_programs()
    if name in progs:
        if _engine and _engine.is_running and _engine.program_name == name:
            _engine.stop()
        del progs[name]
        _save_programs(progs)
        _record_event("program_delete", name=name)
        socketio.emit("programs", progs)


@socketio.on("load_program")
def on_load_program(data):
    name = str(data.get("name", "")).strip()
    progs = _load_programs()
    if name not in progs:
        socketio.emit("error", {"message": f"Programm '{name}' nicht gefunden"},
                      to=request.sid)
        return
    if _engine.is_running:
        _engine.stop()
    _engine.load(progs[name])
    socketio.emit("program_loaded", progs[name])
    _record_event("program_load", name=name)


@socketio.on("run_program")
def on_run_program(data):
    name = str(data.get("name", "")).strip()
    if name:
        progs = _load_programs()
        if name not in progs:
            socketio.emit("error", {"message": f"Programm '{name}' nicht gefunden"},
                          to=request.sid)
            return
        if _engine.is_running:
            _engine.stop()
        _engine.load(progs[name])
    try:
        _engine.start()
    except Exception as e:
        socketio.emit("error", {"message": f"Start fehlgeschlagen: {e}"}, to=request.sid)
        return
    _record_event("program_run", name=_engine.program_name)


@socketio.on("stop_program")
def on_stop_program(_data=None):
    if _engine.is_running:
        _engine.stop()
        _record_event("program_stop")


def _shutdown(*_):
    log.info("shutting down")
    _save_stats(force=True)
    with _player_lock:
        _stop_player_locked()
    if _engine and _engine.is_running:
        _engine.stop()
    if _gpio_provider:
        _gpio_provider.close()
    _mqtt.stop()
    pf.set_outputs(0x00)
    pf.close()
    os._exit(0)


def main():
    global _engine, _gpio_provider, _ds18b20_provider, _stats, _webhooks, \
        _pattern_triggers, _settings

    _settings = _load_settings()
    _stats.update(_load_stats())
    _webhooks = _load_webhooks()
    _pattern_triggers = _load_triggers()

    _gpio_provider = hardware.GpioProvider()
    _ds18b20_provider = hardware.DS18B20Provider()

    _engine = logic.Engine(
        pf,
        on_status=_on_engine_status,
        on_outputs=_on_engine_outputs,
        on_block_state=_on_engine_block_states,
        gpio_provider=_gpio_provider,
        ds18b20_provider=_ds18b20_provider,
        pattern_provider=_PatternProvider(),
    )

    _mqtt.configure(_settings.get("mqtt", {}))

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    socketio.start_background_task(_input_poll_loop)
    log.info("starting on http://0.0.0.0:5000")
    socketio.run(app, host="0.0.0.0", port=5000, allow_unsafe_werkzeug=True)


if __name__ == "__main__":
    main()
