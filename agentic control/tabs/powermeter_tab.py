# tabs/powermeter_tab.py
"""
Power meter — live reading from the Thorlabs PM16 (placed in the beam by hand).

  * Start / Stop the live reading: big readout plus a rolling plot
  * wavelength (nm) and range (auto, or the largest expected power in µW)
  * integration time (ms): every reading averages the power for this long.
    The same setting is used by the "Power meter" measurement in the scan tabs
  * the live view pauses automatically while a scan runs (optional), so it
    does not compete with the scan for the meter

There are no power tuners on this microscope (not enough rotation mounts).
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque

import numpy as np
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QDoubleValidator, QFont
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QGroupBox, QPushButton, QLineEdit,
    QLabel, QComboBox, QCheckBox, QScrollArea, QFrame,
)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

from helpers.scan_common import GuiCaller, compact_controls

TAB_NAME = "Power Meter"
WINDOWS_S = ["10", "30", "60", "300", "all"]
MAX_SAMPLES = 100_000


def _fmt_uw(p: float) -> str:
    if not math.isfinite(p):
        return "– µW"
    a = abs(p)
    if a >= 1000:
        return f"{p / 1000:.4g} mW"
    if a >= 1 or a == 0:
        return f"{p:.4g} µW"
    return f"{p * 1000:.4g} nW"


class PowerMeterTab(QWidget):
    sample_sig = pyqtSignal(float, float, float, int)    # t, mean µW, std µW, n
    status_sig = pyqtSignal(str)
    running_sig = pyqtSignal(bool)
    refresh_sig = pyqtSignal()
    monitor_sig = pyqtSignal(str)

    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.state = controller.state
        self.pm = controller.get_instrument("PowerMeter")
        self._gui = GuiCaller(self)
        self.t: deque = deque(maxlen=MAX_SAMPLES)
        self.p: deque = deque(maxlen=MAX_SAMPLES)
        self._t0 = time.time()
        self._live = False
        self._gen = 0              # each Start gets a new number; older reader threads exit
        self._thread: threading.Thread | None = None
        self._pause_during_scans = bool(self.state.settings.get("pm_pause_during_scans", True))
        st = self.state.settings

        big = QFont(); big.setPointSize(36); big.setBold(True)
        self.power_lbl = QLabel("– µW"); self.power_lbl.setFont(big)
        self.power_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.detail_lbl = QLabel(""); self.detail_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        run_box = QGroupBox("Live reading")
        rl = QVBoxLayout(run_box)
        row = QHBoxLayout()
        self.start_btn = QPushButton("Start"); self.start_btn.clicked.connect(self.start_live)
        self.stop_btn = QPushButton("Stop"); self.stop_btn.clicked.connect(self.stop_live)
        self.stop_btn.setEnabled(False)
        self.start_btn.setStyleSheet("font-weight:bold;")
        row.addWidget(self.start_btn); row.addWidget(self.stop_btn)
        rl.addLayout(row)
        self.pause_scans_chk = QCheckBox("Pause automatically during scans")
        self.pause_scans_chk.setToolTip(
            "Stop the live reads while any scan, sweep, alignment or focus search runs, so the "
            "live view does not compete with a scan that measures power. Resumes afterwards.")
        self.pause_scans_chk.setChecked(self._pause_during_scans)
        self.pause_scans_chk.toggled.connect(self._on_pause_scans_toggled)
        rl.addWidget(self.pause_scans_chk)
        self.monitor_lbl = QLabel("Stopped.")
        rl.addWidget(self.monitor_lbl)

        set_box = QGroupBox("Settings")
        sf = QFormLayout(set_box)
        self.wavelength = QLineEdit("" if st.get("pm_wavelength_nm") is None
                                    else f"{float(st['pm_wavelength_nm']):g}")
        self.wavelength.setValidator(QDoubleValidator(100, 20000, 3, self))
        wl_btn = QPushButton("Set"); wl_btn.clicked.connect(self._set_wavelength)
        wl_row = QHBoxLayout(); wl_row.addWidget(self.wavelength); wl_row.addWidget(wl_btn)
        sf.addRow("Wavelength (nm):", wl_row)

        self.range_mode = QComboBox(); self.range_mode.addItems(["Auto", "Manual"])
        self.range_val = QLineEdit()
        self.range_val.setValidator(QDoubleValidator(1e-6, 1e9, 6, self))
        self.range_val.setPlaceholderText("max µW")
        self.range_val.setToolTip("Largest power you expect (µW); the meter picks the "
                                  "smallest range that holds it.")
        rng = st.get("pm_range_uw", "AUTO")
        if isinstance(rng, (int, float)):
            self.range_mode.setCurrentText("Manual"); self.range_val.setText(f"{float(rng):g}")
        self.range_mode.currentTextChanged.connect(
            lambda t: self.range_val.setEnabled(t == "Manual"))
        self.range_val.setEnabled(self.range_mode.currentText() == "Manual")
        rng_btn = QPushButton("Set"); rng_btn.clicked.connect(self._set_range)
        rng_row = QHBoxLayout()
        rng_row.addWidget(self.range_mode); rng_row.addWidget(self.range_val); rng_row.addWidget(rng_btn)
        sf.addRow("Range:", rng_row)

        self.integ = QLineEdit(f"{float(st.get('pm_integration_ms', 100.0)):g}")
        self.integ.setValidator(QDoubleValidator(0, 60000, 3, self))
        self.integ.setToolTip("Each reading averages the power for this long. Used by the live "
                              "view and by the 'Power meter' measurement in every scan tab.")
        self.integ.editingFinished.connect(self._set_integration)
        sf.addRow("Integration time (ms):", self.integ)

        read_btn = QPushButton("Read settings from meter"); read_btn.clicked.connect(self._read_settings)
        sf.addRow(read_btn)
        self.info_lbl = QLabel(); self.info_lbl.setStyleSheet("font-family:Consolas;")
        sf.addRow(self.info_lbl)

        plot_box = QGroupBox("Plot")
        pf = QFormLayout(plot_box)
        self.window = QComboBox(); self.window.addItems(WINDOWS_S); self.window.setCurrentText("30")
        self.window.currentTextChanged.connect(self._redraw)
        clear_btn = QPushButton("Clear plot"); clear_btn.clicked.connect(self._clear)
        pf.addRow("Window (s):", self.window)
        pf.addRow(clear_btn)

        self.status_lbl = QLabel("Power meter connected." if self.pm else
                                 "Power meter NOT connected (it must be plugged in when the "
                                 "program starts) — controls disabled.")
        self.status_lbl.setWordWrap(True)

        ctrl_w = QWidget(); ctrl = QVBoxLayout(ctrl_w)
        for w in (run_box, set_box, plot_box, self.status_lbl):
            ctrl.addWidget(w)
        ctrl.addStretch(1)
        for box in (run_box, set_box):
            box.setEnabled(self.pm is not None)
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(ctrl_w)
        compact_controls(scroll, ctrl_w, max_width=420)

        self.fig = Figure(figsize=(9, 5), tight_layout=True, facecolor="#f5f5f5")
        self.ax = self.fig.add_subplot(111)
        self.ax.set_facecolor("#ffffff")
        self._line, = self.ax.plot([], [], "o-", markersize=3, linewidth=1.2, color="#2980b9")
        self.canvas = FigureCanvas(self.fig)

        right = QVBoxLayout()
        right.addWidget(self.power_lbl)
        right.addWidget(self.detail_lbl)
        right.addWidget(self.canvas, 1)

        outer = QHBoxLayout(self)
        outer.addWidget(scroll, 0)
        outer.addLayout(right, 1)

        self.sample_sig.connect(self._on_sample, Qt.ConnectionType.QueuedConnection)
        self.status_sig.connect(self.status_lbl.setText, Qt.ConnectionType.QueuedConnection)
        self.running_sig.connect(self._on_running, Qt.ConnectionType.QueuedConnection)
        self.refresh_sig.connect(self._refresh_info, Qt.ConnectionType.QueuedConnection)
        self.monitor_sig.connect(self._on_monitor_state, Qt.ConnectionType.QueuedConnection)

        self._refresh_info()
        self._redraw()

    # ── Live reading ─────────────────────────────────────────────────────────

    def live_state(self) -> str:
        if self.pm is None:
            return "not connected"
        if not self._live:
            return "stopped"
        if self._pause_during_scans and self.controller.scans_running():
            return "paused (scan running)"
        return "running"

    def start_live(self):
        if self.pm is None or self._live:
            return
        self._live = True
        self._gen += 1
        self.running_sig.emit(True)
        self._thread = threading.Thread(target=self._poll, args=(self._gen,), daemon=True)
        self._thread.start()
        self.controller.log("Power meter live reading started")

    def stop_live(self):
        if not self._live:
            return
        self._live = False
        self.running_sig.emit(False)
        self.controller.log("Power meter live reading stopped")

    def _poll(self, gen: int):
        mine = lambda: self._live and self._gen == gen
        last = None
        while mine():
            state = self.live_state()
            if state != last:
                self.monitor_sig.emit(state)
                if last == "running" and state != "running":
                    self.sample_sig.emit(time.time(), math.nan, math.nan, 0)   # gap in the plot
                last = state
            if state != "running":
                time.sleep(0.1)
                continue
            t = time.time()
            # Integration of 0 ms still takes one reading; never spin faster than 20 Hz.
            mean, std, n = self.pm.read_integrated(self.controller.pm_integration_s(),
                                                   abort=lambda: not mine())
            if mine():
                self.sample_sig.emit(t, mean, std, n)
            rest = 0.05 - (time.time() - t)
            if rest > 0:
                time.sleep(rest)
        if self._gen == gen:
            self.monitor_sig.emit(self.live_state())

    def _on_running(self, on: bool):
        self.start_btn.setEnabled(not on and self.pm is not None)
        self.stop_btn.setEnabled(on)

    def _on_pause_scans_toggled(self, on: bool):
        self._pause_during_scans = bool(on)
        self.state.settings["pm_pause_during_scans"] = bool(on)
        self.controller.save_state()

    def _on_monitor_state(self, state: str):
        self.monitor_lbl.setText({"running": "Reading.", "stopped": "Stopped.",
                                  "paused (scan running)": "Paused while a scan runs.",
                                  }.get(state, state))
        self.monitor_lbl.setStyleSheet("color:#b9770e; font-weight:bold;"
                                       if state.startswith("paused") else "")

    def _on_sample(self, t, mean, std, n):
        self.t.append(t); self.p.append(mean)
        if math.isfinite(mean):
            self.power_lbl.setText(_fmt_uw(mean))
            self.detail_lbl.setText(f"± {_fmt_uw(std)} (std of {n} reads in "
                                    f"{self.controller.pm_integration_s() * 1000:g} ms)")
        self._redraw()

    def _redraw(self):
        if self.t:
            t = np.asarray(self.t) - self._t0
            p = np.asarray(self.p)
            w = self.window.currentText()
            m = np.ones_like(t, bool) if w == "all" else t >= t[-1] - float(w)
            t, p = t[m], p[m]
            self._line.set_data(t, p)
            if len(t):
                lo, hi = float(t.min()), float(t.max())
                self.ax.set_xlim(lo, hi + 0.1 if hi > lo else lo + 10)
            fin = p[np.isfinite(p)]
            if len(fin):
                pmin, pmax = float(fin.min()), float(fin.max())
                pad = 0.1 * (pmax - pmin) if pmax > pmin else max(abs(pmax) * 0.1, 1e-3)
                self.ax.set_ylim(min(0.0, pmin - pad), pmax + pad)
        else:
            self._line.set_data([], [])
        self.ax.set_title("Live power")
        self.ax.set_xlabel("time since program start (s)")
        self.ax.set_ylabel("Power (µW)")
        self.ax.grid(True, alpha=0.3)
        self.canvas.draw_idle()

    def _clear(self):
        self.t.clear(); self.p.clear()
        self._redraw()

    # ── Settings ─────────────────────────────────────────────────────────────

    def _async(self, fn, done_msg):
        def run():
            try:
                fn()
                self.status_sig.emit(done_msg)
            except Exception as e:
                self.status_sig.emit(f"Error: {e}")
            try:
                if self.pm is not None:
                    self.pm.refresh_settings()
            except Exception:
                pass
            self.refresh_sig.emit()
            self.controller.save_state()
        threading.Thread(target=run, daemon=True).start()

    def _set_wavelength(self):
        try:
            nm = float(self.wavelength.text())
        except ValueError:
            return
        self._async(lambda: self.pm.set_wavelength(nm), f"Wavelength {nm:g} nm.")
        self.controller.log(f"Power meter wavelength {nm:g} nm")

    def _set_range(self):
        if self.range_mode.currentText() == "Auto":
            self._async(lambda: self.pm.set_range("AUTO"), "Auto range.")
            self.controller.log("Power meter range auto")
            return
        try:
            uw = float(self.range_val.text())
        except ValueError:
            self.status_lbl.setText("Enter the largest expected power in µW for a manual range.")
            return
        self._async(lambda: self.pm.set_range(uw), f"Range set for up to {_fmt_uw(uw)}.")
        self.controller.log(f"Power meter range for {uw:g} µW")

    def _set_integration(self):
        try:
            self.controller.set_pm_integration_ms(float(self.integ.text()))
        except ValueError as e:
            self.status_lbl.setText(str(e))
            return
        self.controller.save_state()
        self._refresh_info()

    def _read_settings(self):
        if self.pm is not None:
            self._async(lambda: None, "Read settings from the power meter.")

    def _refresh_info(self):
        st = self.state.settings
        wl = st.get("pm_wavelength_nm")
        if wl is not None and not self.wavelength.hasFocus():
            self.wavelength.setText(f"{float(wl):g}")
        if not self.integ.hasFocus():
            self.integ.setText(f"{float(st.get('pm_integration_ms', 100.0)):g}")
        auto, upper = st.get("pm_range_auto"), st.get("pm_range_upper_uw")
        rng = "–" if auto is None else ("auto" if auto else "manual")
        if upper is not None:
            rng += f", now {_fmt_uw(float(upper))} full scale"
        self.info_lbl.setText(
            f"meter      {st.get('pm_reference') or '–'}\n"
            f"wavelength {'–' if wl is None else f'{float(wl):g} nm'}\n"
            f"range      {rng}\n"
            f"integrate  {float(st.get('pm_integration_ms', 100.0)):g} ms")

    # ── Agent API ────────────────────────────────────────────────────────────

    def get_settings(self) -> dict:
        st = self.state.settings
        last = next((v for v in reversed(self.p) if math.isfinite(v)), None)
        return {
            "power_meter_connected": self.pm is not None,
            "live_reading": self.live_state(),
            "last_live_power_uw": last,
            "wavelength_nm": st.get("pm_wavelength_nm"),
            "range": st.get("pm_range_uw"),
            "range_auto": st.get("pm_range_auto"),
            "range_full_scale_uw": st.get("pm_range_upper_uw"),
            "integration_ms": st.get("pm_integration_ms"),
            "pause_during_scans": self._pause_during_scans,
        }

    def apply_settings(self, s: dict) -> list[str]:
        """wavelength_nm, range ('AUTO' or max µW), integration_ms, live (bool),
        pause_during_scans (bool)."""
        warnings = []
        if "integration_ms" in s:
            try:
                self.controller.set_pm_integration_ms(float(s["integration_ms"]))
            except ValueError as e:
                warnings.append(str(e))
        if "pause_during_scans" in s:
            self._gui.call(lambda v=bool(s["pause_during_scans"]): self.pause_scans_chk.setChecked(v))
        needs_pm = any(k in s for k in ("wavelength_nm", "range", "live"))
        if needs_pm and self.pm is None:
            warnings.append("Power meter is not connected")
        elif self.pm is not None:
            try:
                if "wavelength_nm" in s:
                    self.pm.set_wavelength(float(s["wavelength_nm"]))
                if "range" in s:
                    r = s["range"]
                    self.pm.set_range("AUTO" if str(r).strip().upper() == "AUTO" else float(r))
                self.pm.refresh_settings()
            except Exception as e:
                warnings.append(str(e))
            if "live" in s:
                self._gui.call(self.start_live if s["live"] else self.stop_live)
        self.controller.save_state()
        self.refresh_sig.emit()
        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
        return warnings

    def read_power(self) -> dict:
        """One integrated reading (the same averaging a scan point uses)."""
        if self.pm is None:
            return {"error": "Power meter is not connected"}
        mean, std, n = self.controller.read_power_integrated()
        self.sample_sig.emit(time.time(), mean, std, n)
        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
        return {"power_uw": mean, "std_uw": std, "readings": n,
                "integration_ms": self.state.settings.get("pm_integration_ms"),
                "wavelength_nm": self.state.settings.get("pm_wavelength_nm")}

    def closeEvent(self, event):
        self._live = False
        event.accept()
