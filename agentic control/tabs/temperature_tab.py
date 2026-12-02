# tabs/temperature_tab.py
"""
Temperature control — Lake Shore 335 (the old temperature_control_v2 program).

  * live plot of the temperature (input A) and heater output vs time, with a
    choice of time window and read interval
  * setpoint, and "Set and wait" which blocks until the temperature has
    settled (the same wait a "Temperature (K)" scan axis uses)
  * heater range (off / low / medium / high)
  * heater mode: closed loop (PID to the setpoint) or manual output %
  * PID P, I, D
  * the settle rule used by scans: tolerance (K), hold time (s), timeout (s)
  * save the recorded temperature log to a text file
"""
from __future__ import annotations

import math
import os
import threading
import time
from collections import deque

import numpy as np
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QDoubleValidator, QFont
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QGridLayout, QGroupBox, QPushButton,
    QLineEdit, QLabel, QComboBox, QMessageBox, QFileDialog, QScrollArea, QFrame, QCheckBox,
)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

from drivers.Lakeshore335 import RANGES
from helpers.scan_common import GuiCaller, compact_controls, header_text, unique_name
from helpers.state_header import instrument_state_lines

TAB_NAME = "Temperature"
WINDOWS_S = ["60", "300", "600", "1800", "3600", "all"]
INTERVALS_S = ["0.5", "1", "2", "5", "10"]
MAX_SAMPLES = 200_000


class TemperatureTab(QWidget):
    sample_sig = pyqtSignal(float, float, float)     # t, T, heater
    status_sig = pyqtSignal(str)
    refresh_sig = pyqtSignal()
    monitor_sig = pyqtSignal(str)

    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.state = controller.state
        self.ls = controller.get_instrument("Lakeshore")
        self._gui = GuiCaller(self)
        self.t: deque = deque(maxlen=MAX_SAMPLES)
        self.temp: deque = deque(maxlen=MAX_SAMPLES)
        self.heat: deque = deque(maxlen=MAX_SAMPLES)
        self._t0 = time.time()
        self._interval = 1.0
        self._running = True
        self._stop_wait = [False]
        self._waiting = False
        st = self.state.settings
        dv = QDoubleValidator(-1e9, 1e9, 6, self)
        dv_pos = QDoubleValidator(0.0, 1e9, 6, self)

        big = QFont(); big.setPointSize(22); big.setBold(True)
        self.temp_lbl = QLabel("– K"); self.temp_lbl.setFont(big)
        self.heat_lbl = QLabel("heater –"); self.info_lbl = QLabel()
        self.info_lbl.setStyleSheet("font-family:Consolas;")

        sp_box = QGroupBox("Setpoint")
        sf = QGridLayout(sp_box)
        self.setpoint = QLineEdit("" if st.get("temp_setpoint_k") is None else f"{st['temp_setpoint_k']:g}")
        self.setpoint.setValidator(dv_pos)
        set_btn = QPushButton("Set"); set_btn.clicked.connect(self._set_setpoint)
        wait_btn = QPushButton("Set and wait"); wait_btn.clicked.connect(self._set_and_wait)
        wait_btn.setToolTip("Set the setpoint and wait until the temperature has settled "
                            "(tolerance / hold time below).")
        stop_btn = QPushButton("Stop waiting"); stop_btn.clicked.connect(self.stop)
        sf.addWidget(QLabel("Setpoint (K):"), 0, 0); sf.addWidget(self.setpoint, 0, 1)
        sf.addWidget(set_btn, 0, 2)
        sf.addWidget(wait_btn, 1, 1); sf.addWidget(stop_btn, 1, 2)

        settle_box = QGroupBox("Settled when (used by 'Set and wait' and scans)")
        stf = QFormLayout(settle_box)
        self.tol = QLineEdit(f"{st.get('temp_tolerance_k', 0.5):g}"); self.tol.setValidator(dv_pos)
        self.hold = QLineEdit(f"{st.get('temp_settle_s', 30):g}"); self.hold.setValidator(dv_pos)
        self.timeout = QLineEdit(f"{st.get('temp_timeout_s', 1800):g}"); self.timeout.setValidator(dv_pos)
        for w in (self.tol, self.hold, self.timeout):
            w.editingFinished.connect(self._apply_settle)
        stf.addRow("within ± (K):", self.tol)
        stf.addRow("for (s):", self.hold)
        stf.addRow("give up after (s):", self.timeout)

        htr_box = QGroupBox("Heater")
        hf = QGridLayout(htr_box)
        self.range = QComboBox(); self.range.addItems([RANGES[i] for i in sorted(RANGES)])
        rng_btn = QPushButton("Set range"); rng_btn.clicked.connect(self._set_range)
        self.mode = QComboBox(); self.mode.addItems(["closed loop (PID)", "manual output"])
        self.manual = QLineEdit("0"); self.manual.setValidator(QDoubleValidator(0, 100, 3, self))
        mode_btn = QPushButton("Apply mode"); mode_btn.clicked.connect(self._apply_mode)
        hf.addWidget(QLabel("Range:"), 0, 0); hf.addWidget(self.range, 0, 1); hf.addWidget(rng_btn, 0, 2)
        hf.addWidget(QLabel("Mode:"), 1, 0); hf.addWidget(self.mode, 1, 1, 1, 2)
        hf.addWidget(QLabel("Manual output (%):"), 2, 0); hf.addWidget(self.manual, 2, 1)
        hf.addWidget(mode_btn, 2, 2)

        pid_box = QGroupBox("PID")
        pf = QGridLayout(pid_box)
        self.p = QLineEdit(); self.i = QLineEdit(); self.d = QLineEdit()
        for col, (lab, w) in enumerate((("P", self.p), ("I", self.i), ("D", self.d))):
            w.setValidator(dv_pos)
            pf.addWidget(QLabel(lab), 0, col); pf.addWidget(w, 1, col)
        pid_btn = QPushButton("Set PID"); pid_btn.clicked.connect(self._set_pid)
        read_btn = QPushButton("Read from controller"); read_btn.clicked.connect(self._read_settings)
        pf.addWidget(pid_btn, 2, 0, 1, 2); pf.addWidget(read_btn, 2, 2)

        plot_box = QGroupBox("Plot / log")
        plf = QFormLayout(plot_box)
        self.window = QComboBox(); self.window.addItems(WINDOWS_S); self.window.setCurrentText("600")
        self.interval = QComboBox(); self.interval.addItems(INTERVALS_S); self.interval.setCurrentText("1")
        self.interval.currentTextChanged.connect(self._set_interval)
        self.window.currentTextChanged.connect(self._redraw)
        clear_btn = QPushButton("Clear plot"); clear_btn.clicked.connect(self._clear)
        self.folder = QLineEdit(os.path.expanduser("~/temperature_logs"))
        self.filename = QLineEdit("temperature_log")
        save_btn = QPushButton("Save log"); save_btn.clicked.connect(self._save)
        browse = QPushButton("Browse…"); browse.clicked.connect(self._browse)
        # Background reads can be paused, by hand or automatically while any
        # scan / sweep / alignment / focus search runs. Scans that use the
        # Temperature axis or a temperature measurement still read it themselves.
        self.pause_chk = QCheckBox("Pause monitoring")
        self.pause_chk.setToolTip("Stop the background temperature/heater reads.")
        self.pause_scans_chk = QCheckBox("Pause automatically during scans")
        self.pause_scans_chk.setToolTip(
            "Stop the background reads while any scan, gate sweep, alignment or focus search "
            "runs, so they add no GPIB traffic; they resume when it finishes. A scan that uses "
            "the Temperature axis or a temperature measurement still reads the Lakeshore itself.")
        self.pause_scans_chk.setChecked(bool(self.state.settings.get("temp_pause_during_scans", True)))
        self._paused = False
        self._pause_during_scans = self.pause_scans_chk.isChecked()
        self.pause_chk.toggled.connect(self._on_pause_toggled)
        self.pause_scans_chk.toggled.connect(self._on_pause_scans_toggled)
        self.monitor_lbl = QLabel("Monitoring.")
        plf.addRow("Window (s):", self.window)
        plf.addRow("Read every (s):", self.interval)
        plf.addRow(self.pause_chk)
        plf.addRow(self.pause_scans_chk)
        plf.addRow(self.monitor_lbl)
        plf.addRow(clear_btn)
        frow = QHBoxLayout(); frow.addWidget(self.folder); frow.addWidget(browse)
        plf.addRow("Folder:", frow)
        srow = QHBoxLayout(); srow.addWidget(self.filename); srow.addWidget(save_btn)
        plf.addRow("File:", srow)

        self.status_lbl = QLabel("Lakeshore 335 connected." if self.ls else
                                 "Lakeshore 335 NOT connected — controls disabled.")
        self.status_lbl.setWordWrap(True)

        ctrl_w = QWidget(); ctrl = QVBoxLayout(ctrl_w)
        for w in (self.temp_lbl, self.heat_lbl, self.info_lbl, sp_box, settle_box, htr_box,
                  pid_box, plot_box, self.status_lbl):
            ctrl.addWidget(w)
        ctrl.addStretch(1)
        for box in (sp_box, htr_box, pid_box):
            box.setEnabled(self.ls is not None)
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(ctrl_w)
        compact_controls(scroll, ctrl_w, max_width=420)

        self.fig = Figure(figsize=(9, 6), tight_layout=True, facecolor="#f5f5f5")
        self.ax = self.fig.add_subplot(111)
        self.ax2 = self.ax.twinx()
        self.canvas = FigureCanvas(self.fig)

        outer = QHBoxLayout(self)
        outer.addWidget(scroll, 0)
        outer.addWidget(self.canvas, 1)

        self.sample_sig.connect(self._on_sample, Qt.ConnectionType.QueuedConnection)
        self.status_sig.connect(self.status_lbl.setText, Qt.ConnectionType.QueuedConnection)
        self.refresh_sig.connect(self._refresh_info, Qt.ConnectionType.QueuedConnection)
        self.monitor_sig.connect(self._on_monitor_state, Qt.ConnectionType.QueuedConnection)
        controller.scan_signals.stop_all.connect(self.stop, Qt.ConnectionType.DirectConnection)

        if self.ls is not None:
            threading.Thread(target=self._read_settings_bg, daemon=True).start()
            threading.Thread(target=self._poll, daemon=True).start()
        self._refresh_info()
        self._redraw()

    # ── Polling ──────────────────────────────────────────────────────────────

    def monitoring_state(self) -> str:
        if self.ls is None:
            return "not connected"
        if self._paused:
            return "paused"
        if self._pause_during_scans and self.controller.scans_running():
            return "paused (scan running)"
        return "monitoring"

    def _poll(self):
        last_state = None
        while self._running:
            state = self.monitoring_state()
            if state != last_state:
                self.monitor_sig.emit(state)
                if state != "monitoring" and last_state == "monitoring":
                    # Break the plotted line so the pause shows as a gap.
                    self.sample_sig.emit(time.time(), math.nan, math.nan)
                last_state = state
            if state != "monitoring":
                time.sleep(0.2)
                continue
            t = time.time()
            temp, heat = self.ls.read_temperature(), self.ls.read_heater()
            self.sample_sig.emit(t, temp, heat)
            # Sleep in short slices so a pause takes effect within 0.2 s.
            while self._running and time.time() - t < self._interval:
                if self.monitoring_state() != "monitoring":
                    break
                time.sleep(0.05)

    def _on_pause_toggled(self, on: bool):
        self._paused = bool(on)
        self.controller.log(f"Temperature monitoring {'paused' if on else 'resumed'}")

    def _on_pause_scans_toggled(self, on: bool):
        self._pause_during_scans = bool(on)
        self.state.settings["temp_pause_during_scans"] = bool(on)
        self.controller.save_state()

    def _on_monitor_state(self, state: str):
        self.monitor_lbl.setText({"monitoring": "Monitoring.",
                                  "paused": "Monitoring paused.",
                                  "paused (scan running)": "Monitoring paused while a scan runs.",
                                  }.get(state, state))
        self.monitor_lbl.setStyleSheet("" if state == "monitoring" else "color:#b9770e; font-weight:bold;")

    def _set_interval(self, text):
        try:
            self._interval = max(0.2, float(text))
        except ValueError:
            pass

    def _on_sample(self, t, temp, heat):
        self.t.append(t); self.temp.append(temp); self.heat.append(heat)
        if math.isfinite(temp):
            self.temp_lbl.setText(f"{temp:.3f} K")
        self.heat_lbl.setText(f"heater {heat:.1f} %" if math.isfinite(heat) else "heater –")
        self._redraw()

    def _redraw(self):
        self.ax.cla(); self.ax2.cla()
        if self.t:
            t = np.asarray(self.t) - self._t0
            w = self.window.currentText()
            m = np.ones_like(t, bool) if w == "all" else t >= t[-1] - float(w)
            self.ax.plot(t[m] / 60, np.asarray(self.temp)[m], color="#2980b9", label="T")
            self.ax2.plot(t[m] / 60, np.asarray(self.heat)[m], color="#c0392b", alpha=0.6,
                          label="heater")
            sp = self.state.settings.get("temp_setpoint_k")
            if sp is not None:
                self.ax.axhline(float(sp), color="#2980b9", linestyle="--", linewidth=0.8)
        self.ax.set_xlabel("time since program start (min)")
        self.ax.set_ylabel("Temperature (K)", color="#2980b9")
        self.ax2.set_ylabel("Heater output (%)", color="#c0392b")
        # cla() on a twin axis puts its label back on the left; keep it on the right.
        self.ax2.yaxis.tick_right()
        self.ax2.yaxis.set_label_position("right")
        self.ax.grid(True, alpha=0.3)
        self.canvas.draw_idle()

    def _clear(self):
        self.t.clear(); self.temp.clear(); self.heat.clear()
        self._redraw()

    # ── Controls ─────────────────────────────────────────────────────────────

    def _need(self):
        if self.ls is None:
            raise RuntimeError("Lakeshore 335 is not connected")
        return self.ls

    def _async(self, fn, done_msg=None):
        def run():
            try:
                out = fn()
                self.status_sig.emit(done_msg or (str(out) if out is not None else "Done."))
            except Exception as e:
                self.status_sig.emit(f"Error: {e}")
            self.refresh_sig.emit()
            self.controller.save_state()
        threading.Thread(target=run, daemon=True).start()

    def _set_setpoint(self):
        try:
            k = float(self.setpoint.text())
        except ValueError:
            return
        self._async(lambda: self._need().set_setpoint(k), f"Setpoint {k:g} K.")
        self.controller.log(f"Temperature setpoint {k:g} K")

    def _set_and_wait(self):
        try:
            k = float(self.setpoint.text())
        except ValueError:
            return
        if self._waiting:
            return
        threading.Thread(target=self.set_temperature_blocking, args=(k,), daemon=True).start()

    def stop(self):
        self._stop_wait[0] = True

    def _apply_settle(self):
        try:
            self.state.settings["temp_tolerance_k"] = abs(float(self.tol.text()))
            self.state.settings["temp_settle_s"] = abs(float(self.hold.text()))
            self.state.settings["temp_timeout_s"] = abs(float(self.timeout.text()))
            self.controller.save_state()
        except ValueError:
            pass

    def _set_range(self):
        rng = self.range.currentIndex()
        self._async(lambda: self._need().set_range(rng), f"Heater range {RANGES[rng]}.")
        self.controller.log(f"Heater range {RANGES[rng]}")

    def _apply_mode(self):
        if self.mode.currentIndex() == 0:
            self._async(lambda: self._need().set_closed_loop(), "Heater in closed loop (PID).")
        else:
            try:
                pct = float(self.manual.text())
            except ValueError:
                return
            self._async(lambda: self._need().set_manual_output(pct), f"Manual heater output {pct:g} %.")

    def _set_pid(self):
        try:
            p, i, d = float(self.p.text()), float(self.i.text()), float(self.d.text())
        except ValueError:
            QMessageBox.warning(self, "PID", "Enter numbers for P, I and D.")
            return
        self._async(lambda: self._need().set_pid(p, i, d), f"PID set to {p:g}, {i:g}, {d:g}.")

    def _read_settings_bg(self):
        """Read range / PID / mode / setpoint from the controller (any thread)."""
        try:
            ls = self._need()
            st = self.state.settings
            st["heater_range"] = RANGES.get(ls.get_range(), "unknown")
            st["temp_pid"] = list(ls.get_pid())
            st["heater_mode"] = ls.get_mode()
            st["temp_setpoint_k"] = ls.get_setpoint()
            self.status_sig.emit("Read settings from the Lakeshore.")
        except Exception as e:
            self.status_sig.emit(f"Could not read settings: {e}")
        self.refresh_sig.emit()

    def _read_settings(self):
        threading.Thread(target=self._read_settings_bg, daemon=True).start()

    def _refresh_info(self):
        st = self.state.settings
        pid = st.get("temp_pid")
        if pid and not (self.p.hasFocus() or self.i.hasFocus() or self.d.hasFocus()):
            self.p.setText(f"{pid[0]:g}"); self.i.setText(f"{pid[1]:g}"); self.d.setText(f"{pid[2]:g}")
        if st.get("heater_range") in RANGES.values():
            self.range.setCurrentText(st["heater_range"])
        sp = st.get("temp_setpoint_k")
        if sp is not None and not self.setpoint.hasFocus():
            self.setpoint.setText(f"{float(sp):g}")
        self.info_lbl.setText(
            f"setpoint {'–' if sp is None else f'{float(sp):g} K'}\n"
            f"range    {st.get('heater_range') or '–'}\n"
            f"mode     {st.get('heater_mode') or '–'}")
        self._redraw()

    # ── Saving ───────────────────────────────────────────────────────────────

    def _browse(self):
        path = QFileDialog.getExistingDirectory(self, "Choose folder", self.folder.text())
        if path:
            self.folder.setText(path)

    def save_data(self, filename: str | None = None) -> str:
        return self._gui.call(lambda: self._save_gui(filename))

    def _save_gui(self, filename=None) -> str:
        if not self.t:
            raise RuntimeError("No temperature readings recorded yet.")
        if filename:
            self.filename.setText(filename.strip())
        folder = self.folder.text().strip()
        os.makedirs(folder, exist_ok=True)
        base = unique_name(folder, self.filename.text().strip() or "temperature_log")
        self.filename.setText(base)
        path = os.path.join(folder, base + ".txt")
        lines = ["Temperature log — white-light microscope (Lakeshore 335, input A, output 1)",
                 f"Saved: {time.strftime('%Y-%m-%d %H:%M:%S')}", "",
                 *instrument_state_lines(self.controller), "",
                 "Columns: unix_time(s) T(K) heater(%)"]
        np.savetxt(path, np.column_stack([self.t, self.temp, self.heat]),
                   header=header_text(lines), comments="", fmt="%.6f", encoding="utf-8")
        self.controller.log(f"Temperature log saved: {path}")
        return path

    def _save(self):
        try:
            path = self._save_gui()
        except Exception as e:
            QMessageBox.information(self, "Save", str(e))
            return
        QMessageBox.information(self, "Saved", f"Saved:\n{path}")

    # ── Agent / scan API ─────────────────────────────────────────────────────

    def set_temperature_blocking(self, kelvin: float) -> dict:
        if self.ls is None:
            return {"error": "Lakeshore 335 is not connected"}
        self._stop_wait[0] = False
        self._waiting = True
        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
        try:
            final = self.controller.set_temperature_blocking(
                kelvin, abort=lambda: self._stop_wait[0], status_cb=self.status_sig.emit)
        except Exception as e:
            self.status_sig.emit(f"Stopped: {e}")
            return {"error": str(e)}
        finally:
            self._waiting = False
            self.refresh_sig.emit()
            self.controller.save_state()
        self.controller.log(f"Temperature settled at {final:.3f} K (setpoint {kelvin:g} K)")
        return {"status": "settled", "setpoint_k": float(kelvin), "temperature_k": final}

    def get_settings(self) -> dict:
        st = self.state.settings

        def last_finite(seq):        # pauses leave NaN gap markers in the log
            return next((v for v in reversed(seq) if math.isfinite(v)), None)

        return {
            "lakeshore_connected": self.ls is not None,
            "temperature_k": last_finite(self.temp), "heater_percent": last_finite(self.heat),
            "monitoring": self.monitoring_state(),
            "monitoring_paused": self._paused, "pause_during_scans": self._pause_during_scans,
            "setpoint_k": st.get("temp_setpoint_k"), "heater_range": st.get("heater_range"),
            "heater_range_options": list(RANGES.values()), "heater_mode": st.get("heater_mode"),
            "pid": st.get("temp_pid"),
            "settle_tolerance_k": st.get("temp_tolerance_k"), "settle_time_s": st.get("temp_settle_s"),
            "settle_timeout_s": st.get("temp_timeout_s"), "waiting": self._waiting,
        }

    def apply_settings(self, s: dict) -> list[str]:
        """Heater range / mode / PID / settle rule / monitoring pause.

        The setpoint goes through set_temperature.
        """
        warnings = []
        ls = self.ls
        # The checkboxes live on the GUI thread; their handlers set the flags.
        for key, chk in (("monitoring_paused", self.pause_chk),
                         ("pause_during_scans", self.pause_scans_chk)):
            if key in s:
                self._gui.call(lambda c=chk, v=bool(s[key]): c.setChecked(v))
        st = self.state.settings
        for key, state_key in (("settle_tolerance_k", "temp_tolerance_k"),
                               ("settle_time_s", "temp_settle_s"), ("settle_timeout_s", "temp_timeout_s")):
            if key in s:
                st[state_key] = abs(float(s[key]))
        if any(k in s for k in ("heater_range", "heater_mode", "manual_output_percent", "pid")) and ls is None:
            return ["Lakeshore 335 is not connected"]
        try:
            if "heater_range" in s:
                names = {v: k for k, v in RANGES.items()}
                rng = str(s["heater_range"]).lower()
                if rng not in names:
                    warnings.append(f"heater_range must be one of {list(names)}")
                else:
                    ls.set_range(names[rng])
            if "pid" in s:
                p, i, d = (float(v) for v in s["pid"])
                ls.set_pid(p, i, d)
            if s.get("heater_mode") == "closed loop":
                ls.set_closed_loop()
            elif s.get("heater_mode") == "manual":
                ls.set_manual_output(float(s.get("manual_output_percent", 0.0)))
            elif "heater_mode" in s:
                warnings.append("heater_mode must be 'closed loop' or 'manual'")
        except Exception as e:
            warnings.append(str(e))
        self.controller.save_state()
        self.refresh_sig.emit()
        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
        return warnings

    def closeEvent(self, event):
        self._running = False
        self._stop_wait[0] = True
        event.accept()
