"""
Thorlabs PM16 USB power meter (ported from the new microscope's drivers/PM.py).

The power meter is placed in the beam by hand on this microscope (no rail),
so there is no "move into the beam" step and no power tuners.

Differences from the new microscope's driver:
  * the connection must answer *IDN? with a Thorlabs PM16 to count as present
  * it looks for the meter with the shared VISA backend (NI-VISA) first and
    pyvisa-py ('@py') second; the new microscope used '@py' only
  * wavelength uses SENS:CORR:WAV (the documented Thorlabs command; the old
    driver sent SENS:POW:WAV) and auto-range uses SENS:POW:RANG:AUTO ON
  * read_integrated() averages READ? for a set time, used by scans and the
    Power Meter tab
  * a lock, so the live view, scans and the agent never talk over each other

All powers are returned in µW, as on the new microscope.
"""
from __future__ import annotations

import math
import threading
import time

import pyvisa

ID_MATCH = "PM16"


def _is_pm(idn: str) -> bool:
    return ID_MATCH in idn.upper() or ("THORLABS" in idn.upper() and ",PM" in idn.upper())


def _backend_name(rm) -> str:
    try:
        return "pyvisa-py" if type(rm.visalib).__module__.startswith("pyvisa_py") else "NI-VISA"
    except Exception:
        return "VISA"


class PowerMeter:
    def __init__(self, state, rm: pyvisa.ResourceManager | None = None, resource: str = "auto"):
        self.state = state
        self._lock = threading.Lock()
        self.inst = None
        self.idn = ""
        self.resource = ""
        # The new microscope reaches its meter through pyvisa-py ('@py', raw USB
        # via pyusb/libusb). NI-VISA only sees the meter when it is on a VISA
        # (USBTMC) driver, so both are tried, and what each saw is reported.
        managers, notes = [], []
        if rm is not None:
            managers.append(rm)
        else:
            try:
                managers.append(pyvisa.ResourceManager())
            except Exception as e:
                notes.append(f"NI-VISA unavailable ({e})")
        try:
            managers.append(pyvisa.ResourceManager("@py"))
        except Exception as e:
            notes.append(f"pyvisa-py not usable ({type(e).__name__}: {e}) — "
                         "the new microscope uses it: pip install pyvisa-py pyusb libusb-package")

        # Try, in order: an explicit resource, the one remembered from last time, a search.
        wanted = [] if resource in (None, "", "auto") else [resource]
        remembered = state.settings.get("pm_reference")
        if remembered and remembered not in wanted:
            wanted.append(remembered)
        errors = []
        for res in wanted:
            for m in managers:
                if self._try(m, res, errors):
                    break
            if self.inst is not None:
                break
        if self.inst is None:
            for m in managers:
                label = _backend_name(m)
                try:
                    found = list(m.list_resources("USB?*::INSTR"))
                except Exception as e:
                    notes.append(f"{label}: could not list USB ({e})")
                    continue
                notes.append(f"{label} saw: {', '.join(found) if found else 'no USB instruments'}")
                for res in found:
                    if res not in wanted and self._try(m, res, errors):
                        break
                if self.inst is not None:
                    break
        if self.inst is None:
            detail = notes + [e for e in errors if not e.startswith(tuple(wanted))]
            raise RuntimeError("no Thorlabs PM16 found on USB. " + "; ".join(detail))
        state.settings["pm_reference"] = self.resource
        self._w("SENS:POW:UNIT W")
        self._apply_saved()

    def _try(self, rm, res, errors) -> bool:
        inst = None
        try:
            inst = rm.open_resource(res)
            inst.timeout = 2000
            idn = inst.query("*IDN?").strip()
            if not _is_pm(idn):
                inst.close()
                return False
            self.inst, self.idn, self.resource = inst, idn, res
            self.inst.timeout = 5000
            return True
        except Exception as e:
            errors.append(f"{res}: {e}")
            if inst is not None:
                try:
                    inst.close()
                except Exception:
                    pass
            return False

    def _apply_saved(self):
        """Put the last wavelength / range back, then read what the meter reports."""
        st = self.state.settings
        try:
            if st.get("pm_wavelength_nm"):
                self.set_wavelength(float(st["pm_wavelength_nm"]))
            rng = st.get("pm_range_uw", "AUTO")
            self.set_range(rng if rng not in (None, "") else "AUTO")
        except Exception as e:
            print(f"[PM] could not restore settings: {e}")
        self.refresh_settings()

    # ── Low level ────────────────────────────────────────────────────────────

    def _w(self, cmd: str):
        with self._lock:
            self.inst.write(cmd)

    def _q(self, cmd: str) -> str:
        with self._lock:
            return self.inst.query(cmd).strip()

    # ── Settings ─────────────────────────────────────────────────────────────

    def set_wavelength(self, wavelength_nm: float):
        wavelength_nm = float(wavelength_nm)
        if not 100.0 <= wavelength_nm <= 20000.0:
            raise ValueError("wavelength must be in nm (100-20000)")
        self._w(f"SENS:CORR:WAV {wavelength_nm:g}")
        self.state.settings["pm_wavelength_nm"] = wavelength_nm

    def get_wavelength(self) -> float:
        return float(self._q("SENS:CORR:WAV?"))

    def set_range(self, range_uw):
        """'AUTO' for auto-range, or the largest power to expect in µW.

        The meter picks its smallest range that holds that power.
        """
        if isinstance(range_uw, str) and range_uw.strip().upper() == "AUTO":
            self._w("SENS:POW:RANG:AUTO ON")
            self.state.settings["pm_range_uw"] = "AUTO"
            return
        uw = float(range_uw)
        if not uw > 0:
            raise ValueError("range must be 'AUTO' or a power > 0 µW")
        self._w("SENS:POW:RANG:AUTO OFF")
        self._w(f"SENS:POW:RANG {uw * 1e-6:.6e}")
        self.state.settings["pm_range_uw"] = uw

    def get_range(self) -> tuple[bool, float]:
        """(auto-range on, current range upper limit in µW)."""
        auto = self._q("SENS:POW:RANG:AUTO?").strip() in ("1", "ON")
        return auto, float(self._q("SENS:POW:RANG?")) * 1e6

    def refresh_settings(self) -> dict:
        """Read wavelength and range back from the meter into the state."""
        st = self.state.settings
        try:
            st["pm_wavelength_nm"] = self.get_wavelength()
        except Exception as e:
            print(f"[PM] wavelength query failed: {e}")
        try:
            auto, upper = self.get_range()
            st["pm_range_auto"] = auto
            st["pm_range_upper_uw"] = upper
        except Exception as e:
            print(f"[PM] range query failed: {e}")
        return {k: st.get(k) for k in ("pm_wavelength_nm", "pm_range_uw",
                                        "pm_range_auto", "pm_range_upper_uw")}

    # ── Readings ─────────────────────────────────────────────────────────────

    def read_power(self) -> float:
        """One reading in µW."""
        resp = self._q("READ?")
        try:
            return float(resp) * 1e6
        except ValueError:
            raise RuntimeError(f"Unexpected response from power meter: {resp!r}")

    def read_integrated(self, integration_s: float, abort=None) -> tuple[float, float, int]:
        """Average readings for integration_s seconds (at least one reading).

        Returns (mean µW, standard deviation µW, number of readings); NaN if no
        reading succeeded.
        """
        vals = []
        t_end = time.time() + max(0.0, float(integration_s))
        while True:
            try:
                vals.append(self.read_power())
            except Exception as e:
                print(f"[PM] read failed: {e}")
            if time.time() >= t_end or (abort is not None and abort()):
                break
        if not vals:
            return math.nan, math.nan, 0
        n = len(vals)
        mean = sum(vals) / n
        std = math.sqrt(sum((v - mean) ** 2 for v in vals) / n) if n > 1 else 0.0
        return mean, std, n

    def close(self):
        try:
            self.inst.close()
        except Exception:
            pass
