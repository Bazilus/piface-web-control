"""Optional hardware providers consumed by the logic engine.

These are loaded lazily; if the underlying library / device is not present,
each provider degrades to a no-op so the rest of the app still works.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

log = logging.getLogger(__name__)


# ----------------------------------------------------------------------------
# Pi-GPIO direct access
# ----------------------------------------------------------------------------

class GpioProvider:
    """Thin wrapper around gpiozero for raw BCM-GPIO pins.

    Pins requested as input are configured on first use; outputs likewise.
    Falls back to no-op if gpiozero is unavailable.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inputs: dict[int, object] = {}
        self._outputs: dict[int, object] = {}
        self._available = False
        try:
            from gpiozero import Button, LED  # noqa: F401
            self._available = True
            log.info("gpiozero available -- direct Pi GPIO enabled")
        except Exception:
            log.warning("gpiozero not installed -- direct Pi GPIO disabled")

    def read(self, pin: int, pullup: bool = True) -> bool:
        if not self._available:
            return False
        try:
            with self._lock:
                btn = self._inputs.get(pin)
                if btn is None:
                    from gpiozero import Button
                    btn = Button(pin, pull_up=pullup)
                    self._inputs[pin] = btn
            return bool(btn.is_pressed) if pullup else not bool(btn.is_pressed)
        except Exception:
            log.exception("GPIO read pin %s failed", pin)
            return False

    def write(self, pin: int, val: bool) -> None:
        if not self._available:
            return
        try:
            with self._lock:
                led = self._outputs.get(pin)
                if led is None:
                    from gpiozero import LED
                    led = LED(pin)
                    self._outputs[pin] = led
            if val:
                led.on()
            else:
                led.off()
        except Exception:
            log.exception("GPIO write pin %s failed", pin)

    def close(self) -> None:
        for d in list(self._inputs.values()) + list(self._outputs.values()):
            try:
                d.close()
            except Exception:
                pass


# ----------------------------------------------------------------------------
# DS18B20 1-Wire temperature
# ----------------------------------------------------------------------------

_W1_PATH = Path("/sys/bus/w1/devices")


class DS18B20Provider:
    """Reads all DS18B20 sensors on the 1-wire bus. Cached for ~1 second."""

    def __init__(self) -> None:
        self._cache: dict[str, float] = {}
        self._last_read = 0.0
        self._available = _W1_PATH.exists()
        if self._available:
            log.info("1-wire bus available -- DS18B20 enabled")
        else:
            log.warning("/sys/bus/w1/devices not present -- DS18B20 disabled")

    def _list_sensors(self) -> list[str]:
        if not self._available:
            return []
        try:
            return [p.name for p in _W1_PATH.iterdir()
                    if p.name.startswith("28-")]
        except Exception:
            return []

    def read_all(self) -> dict[str, float]:
        import time
        if time.monotonic() - self._last_read < 1.0:
            return dict(self._cache)
        result: dict[str, float] = {}
        for sid in self._list_sensors():
            try:
                f = _W1_PATH / sid / "w1_slave"
                text = f.read_text()
                if "YES" not in text:
                    continue
                idx = text.find("t=")
                if idx < 0:
                    continue
                raw = text[idx + 2:].strip()
                temp_c = int(raw) / 1000.0
                # ignore the "85.0 sentinel" parasitic-power init value
                if temp_c == 85.0 and self._cache.get(sid) is None:
                    continue
                result[sid] = temp_c
            except Exception:
                log.exception("ds18b20 read of %s failed", sid)
        self._last_read = time.monotonic()
        if result:
            self._cache = result
        return dict(self._cache)
