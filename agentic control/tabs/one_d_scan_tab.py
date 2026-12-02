# tabs/one_d_scan_tab.py
"""
1D scan — one axis against any measurement, averaged over repeated scans.

Combines the old OneDscanv6 program (averages, "display averages only",
metadata, ScanNumber/X columns) with the new microscope's 1D tab
(interleaved order, alignment during the scan, agent control).

Display: two plots, each showing one data channel — every individual scan
faintly plus their running average in bold (or the average only).

Saved files:
  <name>.txt  columns  ScanNumber  X  data1 … data9 ('#' header with the
              full instrument state; np.loadtxt(comments="#") reads it)
  <name>.png  the plots
"""
from __future__ import annotations

import math
import os
import threading
import time

import numpy as np
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QDoubleValidator, QIntValidator
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QGridLayout, QGroupBox,
    QPushButton, QLineEdit, QLabel, QComboBox, QCheckBox, QMessageBox,
    QFileDialog, QScrollArea, QFrame, QTextEdit,
)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

from controller import N_CH, counts_as_scan
from drivers.Keithley2400 import GateCurrentLimit
from helpers.scan_common import (
    GATE_CUT, GuiCaller, axis_values, channel_index, compact_controls, figure_png_b64,
    header_text, interleave_order, parse_list, quiet, second_values, unique_name,
)
from helpers.state_header import instrument_state_lines

TAB_NAME = "1D Scan"


class OneDScanTab(QWidget):
    point_sig    = pyqtSignal(int, int, object)     # scan, ix, values
    started_sig  = pyqtSignal(object)
    finished_sig = pyqtSignal(bool, str)
    status_sig   = pyqtSignal(str)

    def __init__(self, controller, alignment_tab=None):
        super().__init__()
        self.controller = controller
        self.state = controller.state
        self.alignment_tab = alignment_tab
        self.AXES = controller.AXES
        self.MEASUREMENTS = controller.MEASUREMENTS
        self._gui = GuiCaller(self)

        self._stop = [False]
        self._thread: threading.Thread | None = None
        self.data: np.ndarray | None = None          # (n_scans, Nx, N_CH)
        self.xs = np.arange(11.0)
        self._p: dict | None = None
        self._scan = 0

        dv = QDoubleValidator(-1e300, 1e300, 9, self)
        dv_pos = QDoubleValidator(0.0, 1e300, 9, self)

        # ── Scan configuration ───────────────────────────────────────────────
        cfg_box = QGroupBox("Scan configuration")
        cf = QFormLayout(cfg_box)
        self.axis = QComboBox(); self.axis.addItems(self.AXES)
        if self.axis.findText("Delay time (ps), wait for stage") >= 0:
            self.axis.setCurrentText("Delay time (ps), wait for stage")
        self.meas = QComboBox(); self.meas.addItems(self.MEASUREMENTS)
        self.start = QLineEdit("-5"); self.start.setValidator(dv)
        self.end = QLineEdit("20"); self.end.setValidator(dv)
        self.step = QLineEdit("1"); self.step.setValidator(dv_pos)
        row = QHBoxLayout()
        for w, tip in ((self.start, "start"), (self.end, "end"), (self.step, "step")):
            w.setToolTip(tip); w.setPlaceholderText(tip); row.addWidget(w)
        self.custom = QCheckBox("Use custom values")
        self.custom_vals = QLineEdit("0, 1, 2, 5, 10, 20")
        self.bg_start = QLineEdit("0"); self.bg_start.setValidator(dv)
        self.bg_end = QLineEdit("0"); self.bg_end.setValidator(dv)
        bg_row = QHBoxLayout(); bg_row.addWidget(self.bg_start); bg_row.addWidget(self.bg_end)
        cf.addRow("Axis:", self.axis)
        cf.addRow("Measurement:", self.meas)
        cf.addRow("start / end / step:", row)
        cf.addRow(self.custom)
        cf.addRow("  values:", self.custom_vals)
        cf.addRow("Line cut BG start : end:", bg_row)

        run_box = QGroupBox("Averages / timing / alignment")
        rf = QFormLayout(run_box)
        self.averages = QLineEdit("1"); self.averages.setValidator(QIntValidator(1, 100000, self))
        self.wait_s = QLineEdit("0.5"); self.wait_s.setValidator(dv_pos)
        self.interleave = QCheckBox("Interleave (every other point out, the rest back)")
        self.align_chk = QCheckBox("Align during scan")
        self.align_n = QLineEdit("20"); self.align_n.setValidator(QIntValidator(1, 10**9, self))
        rf.addRow("Averages (# of scans):", self.averages)
        rf.addRow("Wait per point (s):", self.wait_s)
        rf.addRow(self.interleave)
        rf.addRow(self.align_chk)
        rf.addRow("Align every N points:", self.align_n)

        disp_box = QGroupBox("Display")
        df = QFormLayout(disp_box)
        self.plot1 = QComboBox(); self.plot2 = QComboBox()
        self.avg_only = QCheckBox("Display averages only")
        df.addRow("Plot 1:", self.plot1)
        df.addRow("Plot 2:", self.plot2)
        df.addRow(self.avg_only)

        meta_box = QGroupBox("Metadata")
        mf = QFormLayout(meta_box)
        self.device = QLineEdit("Device1")
        self.pump_power = QLineEdit("N/A"); self.pump_wl = QLineEdit("N/A")
        self.probe_power = QLineEdit("N/A"); self.probe_wl = QLineEdit("N/A")
        self.notes = QTextEdit(); self.notes.setFixedHeight(50)
        for lab, w in (("Device:", self.device), ("Pump power:", self.pump_power),
                       ("Pump wavelength:", self.pump_wl), ("Probe power:", self.probe_power),
                       ("Probe wavelength:", self.probe_wl), ("Notes:", self.notes)):
            mf.addRow(lab, w)

        save_box = QGroupBox("File saving")
        sg = QGridLayout(save_box)
        self.folder = QLineEdit(os.path.expanduser("~/one_d_scans"))
        self.filename = QLineEdit("scan1d_data")
        browse = QPushButton("Browse…"); browse.clicked.connect(self._browse)
        save_btn = QPushButton("Save data"); save_btn.clicked.connect(self._save)
        self.autosave = QCheckBox("Autosave when done"); self.autosave.setChecked(True)
        sg.addWidget(QLabel("Folder:"), 0, 0); sg.addWidget(self.folder, 0, 1); sg.addWidget(browse, 0, 2)
        sg.addWidget(QLabel("File (no ext):"), 1, 0); sg.addWidget(self.filename, 1, 1); sg.addWidget(save_btn, 1, 2)
        sg.addWidget(self.autosave, 2, 0, 1, 3)

        self.start_btn = QPushButton("Start scan"); self.start_btn.clicked.connect(self._start)
        self.stop_btn = QPushButton("Stop scan"); self.stop_btn.clicked.connect(self.stop)
        self.stop_btn.setEnabled(False)
        btns = QHBoxLayout(); btns.addWidget(self.start_btn); btns.addWidget(self.stop_btn)
        self.size_lbl = QLabel()
        self.progress_lbl = QLabel("–")
        self.status_lbl = QLabel("Idle."); self.status_lbl.setWordWrap(True)

        ctrl_w = QWidget(); ctrl = QVBoxLayout(ctrl_w)
        for w in (cfg_box, run_box, disp_box, meta_box, save_box):
            ctrl.addWidget(w)
        ctrl.addLayout(btns)
        for w in (self.size_lbl, self.progress_lbl, self.status_lbl):
            ctrl.addWidget(w)
        ctrl.addStretch(1)
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(ctrl_w)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        compact_controls(scroll, ctrl_w)

        self.fig = Figure(figsize=(9, 7), tight_layout=True, facecolor="#f5f5f5")
        self.ax = self.fig.subplots(2, 1, sharex=True)
        self.canvas = FigureCanvas(self.fig)

        outer = QHBoxLayout(self)
        outer.addWidget(scroll, 0)
        outer.addWidget(self.canvas, 1)

        self.meas.currentIndexChanged.connect(self._refresh_channels)
        for w in (self.plot1, self.plot2):
            w.currentIndexChanged.connect(self._redraw)
        self.avg_only.stateChanged.connect(self._redraw)
        for w in (self.start, self.end, self.step, self.averages, self.wait_s, self.custom_vals):
            w.textChanged.connect(self._update_size)
        self.custom.stateChanged.connect(self._update_size)
        self.point_sig.connect(self._on_point, Qt.ConnectionType.QueuedConnection)
        self.started_sig.connect(self._on_started, Qt.ConnectionType.QueuedConnection)
        self.finished_sig.connect(self._on_finished, Qt.ConnectionType.QueuedConnection)
        self.status_sig.connect(self.status_lbl.setText, Qt.ConnectionType.QueuedConnection)
        controller.scan_signals.stop_all.connect(self.stop, Qt.ConnectionType.DirectConnection)

        self._refresh_channels()
        self.plot2.setCurrentIndex(min(1, self.plot2.count() - 1))
        self._update_size()

    # ── Settings ─────────────────────────────────────────────────────────────

    def _channel_names(self, meas=None) -> list[str]:
        cols = self.controller.measurement_columns(meas or self.meas.currentText())
        return [c if c.startswith("data") else f"data{i + 1}: {c}" for i, c in enumerate(cols)]

    def _refresh_channels(self):
        names = self._channel_names()
        for combo in (self.plot1, self.plot2):
            i = combo.currentIndex()
            combo.blockSignals(True)
            combo.clear(); combo.addItems(names); combo.setCurrentIndex(max(0, i))
            combo.blockSignals(False)
        self._redraw()

    def _values(self) -> np.ndarray:
        if self.custom.isChecked():
            return parse_list(self.custom_vals.text())
        return axis_values(float(self.start.text()), float(self.end.text()), float(self.step.text()))

    def _update_size(self):
        try:
            n = len(self._values()) * max(1, int(self.averages.text() or 1))
            self.size_lbl.setText(f"{n} points (≥ {n * float(self.wait_s.text() or 0) / 60:.1f} min of waiting)")
        except Exception:
            self.size_lbl.setText("Range not valid yet.")

    def _collect(self) -> dict:
        axis, meas = self.axis.currentText(), self.meas.currentText()
        if axis not in self.AXES:
            raise ValueError("Choose an axis.")
        if meas not in self.MEASUREMENTS:
            raise ValueError("Choose a measurement.")
        try:
            xs = self._values()
            p = {"n_avg": int(self.averages.text()), "wait_s": max(0.0, float(self.wait_s.text())),
                 "align_n": max(1, int(self.align_n.text())),
                 "xs2": second_values(axis, xs, float(self.bg_start.text()), float(self.bg_end.text()))}
        except ValueError as e:
            raise ValueError(f"Range / averages / wait are not valid: {e}")
        if len(xs) == 0:
            raise ValueError("The axis has no points.")
        if p["n_avg"] < 1:
            raise ValueError("Averages must be at least 1.")
        self.controller.validate_axis_values(axis, xs)     # e.g. Z above the max height
        p.update({"axis": axis, "measurement": meas, "xs": xs,
                  "custom": self.custom.isChecked(), "interleave": self.interleave.isChecked(),
                  "align": self.align_chk.isChecked()})
        return p

    # ── Running ──────────────────────────────────────────────────────────────

    def _busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _start(self):
        if self._busy():
            return
        try:
            p = self._collect()
        except ValueError as e:
            QMessageBox.warning(self, "Refused" if str(e).startswith("Refused") else "Input error", str(e))
            return
        self._thread = threading.Thread(target=self._run, args=(p,), daemon=True)
        self._thread.start()

    def stop(self):
        self._stop[0] = True

    @counts_as_scan
    def _run(self, p: dict) -> tuple[bool, str]:
        self._stop[0] = False
        abort = lambda: self._stop[0]
        set_x = self.AXES[p["axis"]]
        measure = self.MEASUREMENTS[p["measurement"]]
        xs = p["xs"]
        order = interleave_order(len(xs)) if p["interleave"] else list(range(len(xs)))
        can_align = p["align"] and self.alignment_tab is not None
        self.started_sig.emit(p)
        self.controller.log(f"1D scan: {p['axis']} ({len(xs)} points) meas={p['measurement']} "
                            f"avg={p['n_avg']}")
        aborted, msg, count = False, "1D scan complete.", 0
        try:
            for s in range(p["n_avg"]):
                for ix in order:
                    if abort():
                        break
                    if can_align and count % p["align_n"] == 0:
                        res = self.alignment_tab.run_alignment_blocking(False, stop_flag=self._stop)
                        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
                        if "error" in res and not abort():
                            self.controller.log(f"Alignment during 1D scan failed: {res['error']}")
                    set_x(float(xs[ix]), p["xs2"][ix], abort)
                    if p["wait_s"]:
                        time.sleep(p["wait_s"])
                    if abort():
                        break
                    vals = [float(v) if v is not None else math.nan for v in measure(p["wait_s"], abort)]
                    self.point_sig.emit(s, ix, tuple((vals + [math.nan] * N_CH)[:N_CH]))
                    count += 1
                if abort():
                    break
            if abort():
                aborted, msg = True, "Scan stopped by user."
        except GateCurrentLimit as e:
            aborted, msg = True, f"Scan stopped: {e}"
        except Exception as e:
            aborted, msg = True, f"Scan error: {type(e).__name__}: {e}"
        self.controller.save_state()
        self.controller.log(f"1D scan finished: {msg}")
        self.finished_sig.emit(aborted, msg)
        return aborted, msg

    # ── Live display (GUI thread) ────────────────────────────────────────────

    def _on_started(self, p):
        self._p = p
        self.xs = np.asarray(p["xs"], float)
        self.data = np.full((p["n_avg"], len(self.xs), N_CH), np.nan)
        self._scan = 0
        self.start_btn.setEnabled(False); self.stop_btn.setEnabled(True)
        self.status_lbl.setText("Scanning…")
        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
        self._redraw()

    def _on_point(self, s, ix, vals):
        if self.data is None:
            return
        self.data[s, ix, :] = vals
        self._scan = s
        self.progress_lbl.setText(f"Scan {s + 1}/{self.data.shape[0]} · point {ix + 1}/{len(self.xs)}")
        self._redraw()

    def _on_finished(self, aborted, msg):
        self.start_btn.setEnabled(True); self.stop_btn.setEnabled(False)
        self.status_lbl.setText(msg)
        self._redraw()
        if self.autosave.isChecked() and self.data is not None and np.isfinite(self.data).any():
            try:
                path = self._save_gui()
                self.status_lbl.setText(f"{msg}  Saved {os.path.basename(path)}.")
            except Exception as e:
                self.status_lbl.setText(f"{msg}  Autosave failed: {e}")

    def average(self) -> np.ndarray:
        if self.data is None:
            return np.full((len(self.xs), N_CH), np.nan)
        with quiet():
            return np.nanmean(self.data[: self._scan + 1], axis=0)

    def _redraw(self):
        if not hasattr(self, "canvas"):
            return
        avg = self.average()
        xlab = self._p["axis"] if self._p else self.axis.currentText()
        for ax, combo in zip(self.ax, (self.plot1, self.plot2)):
            ch = max(0, combo.currentIndex())
            ax.cla()
            if self.data is not None and not self.avg_only.isChecked() and self.data.shape[0] > 1:
                for s in range(self._scan + 1):
                    ax.plot(self.xs, self.data[s, :, ch], color="#999999", linewidth=0.8, alpha=0.6)
            m = np.isfinite(avg[:, ch])
            ax.plot(self.xs[m], avg[m, ch], "o-", color="#2980b9", markersize=3, linewidth=1.6,
                    label="average" if self.data is not None and self.data.shape[0] > 1 else None)
            ax.set_ylabel(combo.currentText(), fontsize=8)
            ax.tick_params(labelsize=7)
            ax.grid(True, alpha=0.3)
            if ax.get_legend_handles_labels()[1]:
                ax.legend(fontsize=7)
        self.ax[1].set_xlabel(xlab, fontsize=8)
        self.canvas.draw_idle()

    # ── Saving ───────────────────────────────────────────────────────────────

    def _browse(self):
        path = QFileDialog.getExistingDirectory(self, "Choose folder", self.folder.text())
        if path:
            self.folder.setText(path)

    def save_data(self, filename: str | None = None) -> str:
        return self._gui.call(lambda: self._save_gui(filename))

    def _save_gui(self, filename=None) -> str:
        if self.data is None or self._p is None:
            raise RuntimeError("No scan data to save — run a scan first.")
        p = self._p
        if filename:
            self.filename.setText(filename.strip())
        folder = self.folder.text().strip()
        os.makedirs(folder, exist_ok=True)
        base = unique_name(folder, self.filename.text().strip() or "scan1d_data")
        self.filename.setText(base)
        txt = os.path.join(folder, base + ".txt")
        xs = p["xs"]
        rng = (f"custom values {list(np.round(xs, 9))}" if p["custom"]
               else f"{xs[0]:g} to {xs[-1]:g}, {len(xs)} points")
        cols = self.controller.measurement_columns(p["measurement"])
        lines = [
            "1D Scan — white-light microscope (agentic control)",
            f"Date/Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Independent Variable: {p['axis']}  ({rng}){'  [interleaved]' if p['interleave'] else ''}",
            f"Dependent Variable (measurement): {p['measurement']}",
            f"Averages: {p['n_avg']}   Wait per point (s): {p['wait_s']}",
            f"Align during scan: {p['align']} (every {p['align_n']} points)",
        ]
        if p["axis"] == GATE_CUT:
            lines.append(f"Line cut back gate: {self.bg_start.text()} to {self.bg_end.text()}")
        lines += [
            f"Device Name: {self.device.text()}",
            f"Pump Power: {self.pump_power.text()}",
            f"Pump Wavelength: {self.pump_wl.text()}",
            f"Probe Power: {self.probe_power.text()}",
            f"Probe Wavelength: {self.probe_wl.text()}",
            f"Additional Notes: {self.notes.toPlainText().strip().replace(chr(10), ' | ')}",
            "",
            *instrument_state_lines(self.controller),
            "",
            "Columns: ScanNumber X " + " ".join(c.replace(" ", "_") for c in cols),
        ]
        n, nx, _ = self.data.shape
        S, X = np.meshgrid(np.arange(n), self.xs, indexing="ij")
        table = np.column_stack([S.ravel(), X.ravel(), self.data.reshape(-1, N_CH)])
        np.savetxt(txt, table, header=header_text(lines), comments="", fmt="%.10g", encoding="utf-8")
        self.fig.savefig(os.path.join(folder, base + ".png"), dpi=150)
        self.controller.log(f"1D scan saved: {txt}")
        return txt

    def _save(self):
        try:
            path = self._save_gui()
        except Exception as e:
            QMessageBox.warning(self, "Save", str(e))
            return
        QMessageBox.information(self, "Saved", f"Saved:\n{path}")

    # ── Agent API ────────────────────────────────────────────────────────────

    _FIELDS = {"start": "start", "end": "end", "step": "step", "custom_values": "custom_vals",
               "line_cut_bg_start": "bg_start", "line_cut_bg_end": "bg_end",
               "averages": "averages", "wait_s": "wait_s", "align_every_n": "align_n",
               "device": "device", "pump_power": "pump_power", "pump_wavelength": "pump_wl",
               "probe_power": "probe_power", "probe_wavelength": "probe_wl",
               "folder": "folder", "filename": "filename"}
    _CHECKS = {"custom": "custom", "interleave": "interleave", "align_enabled": "align_chk",
               "averages_only": "avg_only", "autosave": "autosave"}

    def get_settings(self) -> dict:
        def _get():
            s = {"axis": self.axis.currentText(), "measurement": self.meas.currentText(),
                 "plot_1_channel": self.plot1.currentText(), "plot_2_channel": self.plot2.currentText(),
                 "notes": self.notes.toPlainText(), "size": self.size_lbl.text(),
                 "running": self._busy(), "axes_available": list(self.AXES),
                 "measurements_available": list(self.MEASUREMENTS),
                 "channels_for_measurement": self._channel_names()}
            s.update({k: getattr(self, f).text() for k, f in self._FIELDS.items()})
            s.update({k: getattr(self, f).isChecked() for k, f in self._CHECKS.items()})
            return s
        return self._gui.call(_get)

    def apply_settings(self, s: dict) -> list[str]:
        def _apply():
            warnings = []
            for key, combo in (("axis", self.axis), ("measurement", self.meas)):
                if key in s:
                    idx = combo.findText(str(s[key]))
                    if idx < 0:
                        warnings.append(f"'{s[key]}' is not valid for {key}. Options: "
                                        f"{[combo.itemText(i) for i in range(combo.count())]}")
                    else:
                        combo.setCurrentIndex(idx)
            for key, combo in (("plot_1_channel", self.plot1), ("plot_2_channel", self.plot2)):
                if key in s:
                    idx = channel_index(combo, s[key])
                    if idx < 0:
                        warnings.append(f"'{s[key]}' is not a channel of this measurement")
                    else:
                        combo.setCurrentIndex(idx)
            for k, f in self._FIELDS.items():
                if k in s:
                    getattr(self, f).setText(str(s[k]))
            for k, f in self._CHECKS.items():
                if k in s:
                    getattr(self, f).setChecked(bool(s[k]))
            if "notes" in s:
                self.notes.setPlainText(str(s["notes"]))
            self.controller.scan_signals.activate_tab.emit(TAB_NAME)
            return warnings
        return self._gui.call(_apply)

    def run_scan_blocking(self) -> dict:
        if self._busy():
            return {"error": "A 1D scan is already running"}
        try:
            p = self._gui.call(self._collect)
        except Exception as e:
            return {"error": str(e)}
        self._thread = threading.current_thread()
        try:
            aborted, msg = self._run(p)
        finally:
            self._thread = None
        self._gui.call(lambda: None)
        avg = self._gui.call(self.average)
        stats = {"message": msg, "aborted": aborted, "n_points": len(self.xs),
                 "n_scans": int(p["n_avg"]), "channels": self._channel_names(p["measurement"])}
        for k in range(N_CH):
            v = avg[:, k][np.isfinite(avg[:, k])]
            if v.size:
                i_max = int(np.nanargmax(avg[:, k]))
                stats[f"data{k + 1}"] = {"min": float(f"{v.min():.6g}"), "max": float(f"{v.max():.6g}"),
                                         "mean": float(f"{v.mean():.6g}"),
                                         "x_at_max": float(f"{self.xs[i_max]:.6g}")}
        return {"stats": stats, "png_b64": self._gui.call(lambda: figure_png_b64(self.fig))}
