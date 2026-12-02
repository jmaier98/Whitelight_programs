"""
Lake Shore Model 335 temperature controller (GPIB 12) — sensor input A,
heater output 1, as in the old temperature_control_v2 program.

Differences from the old program's driver:
  * nothing is changed on the controller when the program starts (the old
    one switched the heater on at startup)
  * manual heater output uses the 335's real commands: OUTMODE (open loop)
    + MOUT. The old program sent "HTRMODE" and "HTR 1,<value>", which are
    not 335 commands, so its manual mode had no effect
  * the connection must answer *IDN? to count as present
"""
from __future__ import annotations

import math
import threading

import pyvisa

ADDRESS = "GPIB0::12::INSTR"
OUTPUT = 1
INPUT = "A"
RANGES = {0: "off", 1: "low", 2: "medium", 3: "high"}
MODE_CLOSED_LOOP = 1    # PID
MODE_OPEN_LOOP = 3      # manual output %


class Lakeshore335:
    def __init__(self, state, rm: pyvisa.ResourceManager | None = None, address: str = ADDRESS):
        self.state = state
        self._lock = threading.Lock()
        rm = rm or pyvisa.ResourceManager()
        self.inst = rm.open_resource(address)
        self.inst.read_termination = "\n"
        self.inst.write_termination = "\n"
        self.inst.timeout = 1500
        try:
            self.idn = self.inst.query("*IDN?").strip()
            if not self.idn:
                raise RuntimeError("no reply to *IDN?")
        except Exception:
            self.inst.close()
            raise
        self.inst.timeout = 5000
        try:
            self.state.settings["temp_setpoint_k"] = self.get_setpoint()
        except Exception:
            pass

    def _q(self, cmd: str) -> str:
        with self._lock:
            return self.inst.query(cmd).strip()

    def _w(self, cmd: str):
        with self._lock:
            self.inst.write(cmd)

    # ── Readings ─────────────────────────────────────────────────────────────

    def read_temperature(self) -> float:
        """Input A in kelvin (NaN if the read fails)."""
        try:
            return float(self._q(f"KRDG? {INPUT}"))
        except Exception as e:
            print(f"[Lakeshore335] temperature read failed: {e}")
            return math.nan

    def read_heater(self) -> float:
        """Heater output 1 in % of the range (NaN if the read fails)."""
        try:
            return float(self._q(f"HTR? {OUTPUT}"))
        except Exception as e:
            print(f"[Lakeshore335] heater read failed: {e}")
            return math.nan

    # ── Setpoint / range / PID ───────────────────────────────────────────────

    def set_setpoint(self, kelvin: float):
        self._w(f"SETP {OUTPUT},{float(kelvin):.4f}")
        self.state.settings["temp_setpoint_k"] = float(kelvin)

    def get_setpoint(self) -> float:
        return float(self._q(f"SETP? {OUTPUT}"))

    def set_range(self, rng: int):
        rng = int(rng)
        if rng not in RANGES:
            raise ValueError(f"heater range must be one of {RANGES}")
        self._w(f"RANGE {OUTPUT},{rng}")
        self.state.settings["heater_range"] = RANGES[rng]

    def get_range(self) -> int:
        return int(float(self._q(f"RANGE? {OUTPUT}")))

    def set_pid(self, p: float, i: float, d: float):
        self._w(f"PID {OUTPUT},{float(p)},{float(i)},{float(d)}")
        self.state.settings["temp_pid"] = [float(p), float(i), float(d)]

    def get_pid(self) -> tuple[float, float, float]:
        p, i, d = (float(v) for v in self._q(f"PID? {OUTPUT}").split(","))
        return p, i, d

    # ── Heater mode ──────────────────────────────────────────────────────────

    def _outmode(self) -> list[str]:
        return self._q(f"OUTMODE? {OUTPUT}").split(",")

    def set_closed_loop(self):
        """PID control of output 1 (keeps the configured input and power-up setting)."""
        mode, inp, powerup = (self._outmode() + ["1", "1", "0"])[:3]
        self._w(f"OUTMODE {OUTPUT},{MODE_CLOSED_LOOP},{inp},{powerup}")
        self.state.settings["heater_mode"] = "closed loop (PID)"

    def set_manual_output(self, percent: float):
        """Open-loop heater output at a fixed % of the range."""
        percent = float(percent)
        if not 0.0 <= percent <= 100.0:
            raise ValueError("manual heater output must be 0-100 %")
        mode, inp, powerup = (self._outmode() + ["1", "1", "0"])[:3]
        self._w(f"OUTMODE {OUTPUT},{MODE_OPEN_LOOP},{inp},{powerup}")
        self._w(f"MOUT {OUTPUT},{percent:.3f}")
        self.state.settings["heater_mode"] = f"manual ({percent:g} %)"

    def get_mode(self) -> str:
        try:
            m = int(float(self._outmode()[0]))
        except Exception:
            return "unknown"
        return {0: "off", 1: "closed loop (PID)", 3: "manual (open loop)"}.get(m, f"mode {m}")

    def close(self):
        try:
            self.inst.close()
        except Exception:
            pass
