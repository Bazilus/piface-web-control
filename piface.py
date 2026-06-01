"""MCP23S17 driver for PiFace Digital 2.

Bypasses the legacy `pifacedigitalio` library (broken on current Pi OS kernels)
and talks to the MCP23S17 directly over /dev/spidev0.0.

Port A (output, IODIR=0x00):
  Bits 0..7 = Output 0..7
  Bits 0,1 are also tied to the on-board relays K0, K1.
  All output bits also drive the on-board status LEDs.

Port B (input, IODIR=0xFF, pulled up, polarity-inverted so pressed=1):
  Bits 0..3 = on-board push-switches S1..S4
  Bits 0..7 = screw-terminal inputs 0..7
"""
from __future__ import annotations

import threading
import spidev

# MCP23S17 register addresses (BANK=0)
_IODIRA = 0x00
_IODIRB = 0x01
_IPOLB  = 0x03
_IOCON  = 0x0A
_GPPUB  = 0x0D
_GPIOA  = 0x12
_GPIOB  = 0x13

def _opcode(hw_addr: int, read: bool) -> int:
    return 0x40 | ((hw_addr & 0x07) << 1) | (1 if read else 0)


class PiFace:
    """Driver for one PiFace Digital 2 board.

    For board stacking: pass `hw_addr=1..3`. The first board uses 0
    (HAEN=0 default), additional boards need their JP1/JP2 jumpers set and
    HAEN enabled. The driver enables HAEN whenever hw_addr != 0.
    """

    def __init__(self, bus: int = 0, device: int = 0, speed_hz: int = 1_000_000,
                 hw_addr: int = 0):
        self._spi = spidev.SpiDev()
        self._spi.open(bus, device)
        self._spi.max_speed_hz = speed_hz
        self._spi.mode = 0
        self._lock = threading.Lock()
        self._outputs = 0x00  # cached output byte
        self._hw_addr = hw_addr & 0x03
        self._write_op = _opcode(self._hw_addr, read=False)
        self._read_op = _opcode(self._hw_addr, read=True)
        self._init_chip()

    @property
    def hw_addr(self) -> int:
        return self._hw_addr

    def _init_chip(self) -> None:
        # HAEN bit (0x08 in IOCON) — required for stacking; harmless on single board
        self._write_reg(_IOCON,  0x08 | 0x08)  # SEQOP=0, HAEN=1
        self._write_reg(_IODIRA, 0x00)  # all output
        self._write_reg(_IODIRB, 0xFF)  # all input
        self._write_reg(_GPPUB,  0xFF)  # pull-ups on input
        self._write_reg(_IPOLB,  0xFF)  # invert: pressed/connected reads as 1
        self._write_reg(_GPIOA,  0x00)  # outputs off

    def _write_reg(self, reg: int, value: int) -> None:
        self._spi.xfer2([self._write_op, reg & 0xFF, value & 0xFF])

    def _read_reg(self, reg: int) -> int:
        return self._spi.xfer2([self._read_op, reg & 0xFF, 0x00])[2]

    # --- public API ---

    def read_inputs(self) -> int:
        with self._lock:
            return self._read_reg(_GPIOB)

    def get_outputs(self) -> int:
        with self._lock:
            return self._outputs

    def set_outputs(self, value: int) -> None:
        value &= 0xFF
        with self._lock:
            self._write_reg(_GPIOA, value)
            self._outputs = value

    def set_output(self, index: int, on: bool) -> int:
        if not 0 <= index <= 7:
            raise ValueError("output index 0..7")
        with self._lock:
            if on:
                self._outputs |= (1 << index)
            else:
                self._outputs &= ~(1 << index) & 0xFF
            self._write_reg(_GPIOA, self._outputs)
            return self._outputs

    def toggle_output(self, index: int) -> int:
        if not 0 <= index <= 7:
            raise ValueError("output index 0..7")
        with self._lock:
            self._outputs ^= (1 << index)
            self._outputs &= 0xFF
            self._write_reg(_GPIOA, self._outputs)
            return self._outputs

    def close(self) -> None:
        with self._lock:
            try:
                self._write_reg(_GPIOA, 0x00)
            finally:
                self._spi.close()
