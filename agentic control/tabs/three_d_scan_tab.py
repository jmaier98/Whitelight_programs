# tabs/three_d_scan_tab.py
"""
3D scan — X, Y and Z axes, each any scan axis (stage, delay, Z stage,
waveplates, wavelength, gates…), with up to 9 data channels per point.

Fast-axis modes (as on the new microscope):
  X fast : Z outer, then Y, then X        (an XY image per Z layer)
  Y fast : Z outer, then X, then Y
  Z fast : XY raster outer, full Z sweep at every XY point

Display: the XY image of one Z layer (or the mean over Z), and the Z profile
of the pixel you click.

Saved files:
  <name>.txt  columns  Z  Y  X  data1 … data9, every header line starts with '#'
              (np.loadtxt(comments="#") reads it); the header holds the full
              instrument state
  <name>.npz  data (Nz, Ny, Nx, 9), zs, ys, xs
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
    QFileDialog, QScrollArea, QFrame, QSpinBox,
)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

from controller import N_CH, counts_as_scan
from drivers.Keithley2400 import GateCurrentLimit
from helpers.scan_common import (
    GATE_CUT, GuiCaller, auto_clim, axis_values, channel_index, compact_controls, figure_png_b64,
    header_text, pixel_extent, quiet, second_values, unique_name,
)
from helpers.state_header import instrument_state_lines

TAB_NAME = "3D Scan"
FAST_MODES = ["X fast", "Y fast", "Z fast"]
LAYER_VIEWS = ["Selected Z layer", "Mean over Z"]


class ThreeDScanTab(QWidget):
    point_sig    = pyqtSignal(int, int, int, object)   # iz, iy, ix, values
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
        self.data: np.ndarray | None = None          # (Nz, Ny, Nx, N_CH)
        self.zs = np.arange(3.0); self.xs = np.arange(5.0); self.ys = np.arange(5.0)
        self._p: dict | None = None
        self._cursor = (0, 0)                        # (ix, iy)
        self._live_iz = 0

        dv = QDoubleValidator(-1e300, 1e300, 9, self)
        dv_pos = QDoubleValidator(0.0, 1e300, 9, self)

        # ── Axes ─────────────────────────────────────────────────────────────
        ax_box = QGroupBox("Axes / measurement")
        af = QFormLayout(ax_box)
        self.fast = QComboBox(); self.fast.addItems(FAST_MODES)
        self.meas = QComboBox(); self.meas.addItems(self.MEASUREMENTS)
        af.addRow("Fast axis:", self.fast)

        self.axis, self.start, self.end, self.step = {}, {}, {}, {}
        defaults = {"X": ("X pos (µm)", "0", "10", "1"),
                    "Y": ("Y pos (µm)", "0", "10", "1"),
                    "Z": ("Z pos (mm)", "0", "1", "0.5")}
        for k in ("Z", "X", "Y"):
            name, s0, s1, ds = defaults[k]
            c = QComboBox(); c.addItems(self.AXES)
            if c.findText(name) >= 0:
                c.setCurrentText(name)
            self.axis[k] = c
            self.start[k] = QLineEdit(s0); self.start[k].setValidator(dv)
            self.end[k] = QLineEdit(s1); self.end[k].setValidator(dv)
            self.step[k] = QLineEdit(ds); self.step[k].setValidator(dv_pos)
            row = QHBoxLayout()
            for w, tip in ((self.start[k], "start"), (self.end[k], "end"), (self.step[k], "step")):
                w.setToolTip(f"{k} {tip}"); w.setPlaceholderText(tip)
                row.addWidget(w)
            af.addRow(f"{k} axis:", c)
            af.addRow("  start / end / step:", row)
        af.addRow("Measurement:", self.meas)

        self.bg_start = QLineEdit("0"); self.bg_start.setValidator(dv)
        self.bg_end = QLineEdit("0"); self.bg_end.setValidator(dv)
        bg_row = QHBoxLayout(); bg_row.addWidget(self.bg_start); bg_row.addWidget(self.bg_end)
        af.addRow("Line cut BG start : end:", bg_row)

        # ── Timing / alignment ───────────────────────────────────────────────
        run_box = QGroupBox("Timing / alignment")
        rf = QFormLayout(run_box)
        self.wait_s = QLineEdit("0.5"); self.wait_s.setValidator(dv_pos)
        self.z_reset_s = QLineEdit("0"); self.z_reset_s.setValidator(dv_pos)
        self.z_reset_s.setToolTip("Z fast only: extra wait after Z returns to its start at each XY point.")
        self.align_chk = QCheckBox("Align during scan")
        self.align_n = QLineEdit("50"); self.align_n.setValidator(QIntValidator(1, 10**9, self))
        rf.addRow("Wait per point (s):", self.wait_s)
        rf.addRow("Z reset wait (s):", self.z_reset_s)
        rf.addRow(self.align_chk)
        rf.addRow("Align every N XY points:", self.align_n)

        # ── Display ──────────────────────────────────────────────────────────
        disp_box = QGroupBox("Display")
        df = QFormLayout(disp_box)
        self.channel = QComboBox()
        self.layer_view = QComboBox(); self.layer_view.addItems(LAYER_VIEWS)
        self.layer = QSpinBox(); self.layer.setRange(0, 0)
        self.follow = QCheckBox("Follow live Z layer"); self.follow.setChecked(True)
        df.addRow("Channel:", self.channel)
        df.addRow("Image:", self.layer_view)
        df.addRow("Z layer index:", self.layer)
        df.addRow(self.follow)
        self.cursor_lbl = QLabel("Click the image to choose the Z-profile pixel.")
        self.cursor_lbl.setWordWrap(True)
        df.addRow(self.cursor_lbl)

        # ── Save ─────────────────────────────────────────────────────────────
        save_box = QGroupBox("File saving")
        sg = QGridLayout(save_box)
        self.folder = QLineEdit(os.path.expanduser("~/three_d_scans"))
        self.filename = QLineEdit("scan3d_data")
        browse = QPushButton("Browse…"); browse.clicked.connect(self._browse)
        self.autosave = QCheckBox("Autosave when done"); self.autosave.setChecked(True)
        self.notes = QLineEdit(); self.notes.setPlaceholderText("Notes saved in the header")
        save_btn = QPushButton("Save data"); save_btn.clicked.connect(self._save)
        sg.addWidget(QLabel("Folder:"), 0, 0); sg.addWidget(self.folder, 0, 1); sg.addWidget(browse, 0, 2)
        sg.addWidget(QLabel("File (no ext):"), 1, 0); sg.addWidget(self.filename, 1, 1); sg.addWidget(save_btn, 1, 2)
        sg.addWidget(QLabel("Notes:"), 2, 0); sg.addWidget(self.notes, 2, 1, 1, 2)
        sg.addWidget(self.autosave, 3, 0, 1, 3)

        self.start_btn = QPushButton("Start scan"); self.start_btn.clicked.connect(self._start)
        self.stop_btn = QPushButton("Stop scan"); self.stop_btn.clicked.connect(self.stop)
        self.stop_btn.setEnabled(False)
        btns = QHBoxLayout(); btns.addWidget(self.start_btn); btns.addWidget(self.stop_btn)
        self.size_lbl = QLabel()
        self.progress_lbl = QLabel("–")
        self.status_lbl = QLabel("Idle."); self.status_lbl.setWordWrap(True)

        ctrl_w = QWidget(); ctrl = QVBoxLayout(ctrl_w)
        for w in (ax_box, run_box, disp_box, save_box):
            ctrl.addWidget(w)
        ctrl.addLayout(btns)
        for w in (self.size_lbl, self.progress_lbl, self.status_lbl):
            ctrl.addWidget(w)
        ctrl.addStretch(1)
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(ctrl_w)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        compact_controls(scroll, ctrl_w)

        # ── Plots ────────────────────────────────────────────────────────────
        self.fig = Figure(figsize=(10, 5), tight_layout=True, facecolor="#f5f5f5")
        self.ax_img, self.ax_prof = self.fig.subplots(1, 2, gridspec_kw={"width_ratios": [1.3, 1]})
        self._im = None
        self._cbar = None
        self.canvas = FigureCanvas(self.fig)
        self.canvas.mpl_connect("button_press_event", self._on_click)

        outer = QHBoxLayout(self)
        outer.addWidget(scroll, 0)
        outer.addWidget(self.canvas, 1)

        # ── Signals ──────────────────────────────────────────────────────────
        self.meas.currentIndexChanged.connect(self._refresh_channels)
        for w in (self.channel, self.layer_view):
            w.currentIndexChanged.connect(self._redraw)
        self.layer.valueChanged.connect(self._redraw)
        for k in "XYZ":
            for w in (self.start[k], self.end[k], self.step[k]):
                w.textChanged.connect(self._update_size)
        self.wait_s.textChanged.connect(self._update_size)
        self.point_sig.connect(self._on_point, Qt.ConnectionType.QueuedConnection)
        self.started_sig.connect(self._on_started, Qt.ConnectionType.QueuedConnection)
        self.finished_sig.connect(self._on_finished, Qt.ConnectionType.QueuedConnection)
        self.status_sig.connect(self.status_lbl.setText, Qt.ConnectionType.QueuedConnection)
        controller.scan_signals.stop_all.connect(self.stop, Qt.ConnectionType.DirectConnection)

        self._refresh_channels()
        self._update_size()

    # ── Settings ─────────────────────────────────────────────────────────────

    def _channel_names(self, meas=None) -> list[str]:
        cols = self.controller.measurement_columns(meas or self.meas.currentText())
        return [c if c.startswith("data") else f"data{i + 1}: {c}" for i, c in enumerate(cols)]

    def _refresh_channels(self):
        i = self.channel.currentIndex()
        self.channel.blockSignals(True)
        self.channel.clear(); self.channel.addItems(self._channel_names())
        self.channel.setCurrentIndex(max(0, i))
        self.channel.blockSignals(False)
        self._redraw()

    def _values(self, k) -> np.ndarray:
        return axis_values(float(self.start[k].text()), float(self.end[k].text()),
                           float(self.step[k].text()))

    def _update_size(self):
        try:
            n = len(self._values("X")) * len(self._values("Y")) * len(self._values("Z"))
            t = n * float(self.wait_s.text() or 0)
            self.size_lbl.setText(f"{n} points (≥ {t / 60:.1f} min of waiting)")
        except Exception:
            self.size_lbl.setText("Range not valid yet.")

    def _collect(self) -> dict:
        names = {k: self.axis[k].currentText() for k in "XYZ"}
        if any(n not in self.AXES for n in names.values()):
            raise ValueError("Choose an X, Y and Z axis.")
        if self.meas.currentText() not in self.MEASUREMENTS:
            raise ValueError("Choose a measurement.")
        try:
            vals = {k: self._values(k) for k in "XYZ"}
            wait = max(0.0, float(self.wait_s.text()))
            z_reset = max(0.0, float(self.z_reset_s.text()))
            align_n = max(1, int(self.align_n.text()))
            bg0, bg1 = float(self.bg_start.text()), float(self.bg_end.text())
        except ValueError as e:
            raise ValueError(f"Range / timing values are not valid: {e}")
        for k in "XYZ":                                  # e.g. Z above the max height
            self.controller.validate_axis_values(names[k], vals[k])
        return {
            "axes": names, "vals": vals,
            "vals2": {k: second_values(names[k], vals[k], bg0, bg1) for k in "XYZ"},
            "fast": self.fast.currentText()[0], "measurement": self.meas.currentText(),
            "wait_s": wait, "z_reset_s": z_reset,
            "align": self.align_chk.isChecked(), "align_n": align_n,
        }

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
        set_ = {k: self.AXES[p["axes"][k]] for k in "XYZ"}
        v, v2 = p["vals"], p["vals2"]
        measure = self.MEASUREMENTS[p["measurement"]]
        last = {}

        def move(k, i, force=False):
            """Move axis k to index i, skipping a move to where it already is."""
            if force or last.get(k) != i:
                set_[k](float(v[k][i]), v2[k][i], abort)
                last[k] = i

        def align(count):
            if p["align"] and self.alignment_tab is not None and count % p["align_n"] == 0:
                res = self.alignment_tab.run_alignment_blocking(False, stop_flag=self._stop)
                self.controller.scan_signals.activate_tab.emit(TAB_NAME)
                if "error" in res and not abort():
                    self.controller.log(f"Alignment during 3D scan failed: {res['error']} — continuing")
                last.clear()     # alignment moved the stage: re-send every axis

        def xy_points():
            if p["fast"] == "Y":
                for ix in range(len(v["X"])):
                    for iy in range(len(v["Y"])):
                        yield ix, iy
            else:
                for iy in range(len(v["Y"])):
                    for ix in range(len(v["X"])):
                        yield ix, iy

        def measure_at(iz, ix, iy):
            if p["wait_s"]:
                time.sleep(p["wait_s"])
            vals = [float(x) if x is not None else math.nan for x in measure(p["wait_s"], abort)]
            self.point_sig.emit(iz, iy, ix, tuple((vals + [math.nan] * N_CH)[:N_CH]))

        self.started_sig.emit(p)
        self.controller.log(
            f"3D scan: Z={p['axes']['Z']} X={p['axes']['X']} Y={p['axes']['Y']} "
            f"{len(v['Z'])}x{len(v['Y'])}x{len(v['X'])} fast={p['fast']} meas={p['measurement']}")
        aborted, msg = False, "3D scan complete."
        try:
            count = 0
            if p["fast"] == "Z":
                for ix, iy in xy_points():
                    if abort():
                        break
                    align(count)
                    move("Y", iy); move("X", ix)
                    for iz in range(len(v["Z"])):
                        if abort():
                            break
                        move("Z", iz)
                        if iz == 0 and p["z_reset_s"]:
                            time.sleep(p["z_reset_s"])
                        if abort():
                            break
                        measure_at(iz, ix, iy)
                    count += 1
            else:
                for iz in range(len(v["Z"])):
                    if abort():
                        break
                    move("Z", iz)
                    for ix, iy in xy_points():
                        if abort():
                            break
                        align(count)
                        slow, fast_k = ("Y", "X") if p["fast"] == "X" else ("X", "Y")
                        move(slow, iy if slow == "Y" else ix)
                        move(fast_k, ix if fast_k == "X" else iy)
                        if abort():
                            break
                        measure_at(iz, ix, iy)
                        count += 1
            if abort():
                aborted, msg = True, "Scan stopped by user."
        except GateCurrentLimit as e:
            aborted, msg = True, f"Scan stopped: {e}"
        except Exception as e:
            aborted, msg = True, f"Scan error: {type(e).__name__}: {e}"
        self.controller.save_state()
        self.controller.log(f"3D scan finished: {msg}")
        self.finished_sig.emit(aborted, msg)
        return aborted, msg

    # ── Live display (GUI thread) ────────────────────────────────────────────

    def _on_started(self, p):
        self._p = p
        self.zs, self.xs, self.ys = (np.asarray(p["vals"][k], float) for k in "ZXY")
        self.data = np.full((len(self.zs), len(self.ys), len(self.xs), N_CH), np.nan)
        self._cursor = (0, 0)
        self.layer.setRange(0, len(self.zs) - 1)
        self.start_btn.setEnabled(False); self.stop_btn.setEnabled(True)
        self.status_lbl.setText("Scanning…")
        # The image is reused (set_data) rather than recreated: a colour bar
        # only follows the colour limits of the image it was created with.
        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
        self._redraw()

    def _on_point(self, iz, iy, ix, vals):
        if self.data is None:
            return
        self.data[iz, iy, ix, :] = vals
        self._live_iz = iz
        if self.follow.isChecked() and self.layer.value() != iz:
            self.layer.blockSignals(True); self.layer.setValue(iz); self.layer.blockSignals(False)
        self.progress_lbl.setText(f"Z {iz + 1}/{len(self.zs)} · Y {iy + 1}/{len(self.ys)} · "
                                  f"X {ix + 1}/{len(self.xs)}")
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

    def _image(self) -> np.ndarray:
        ch = max(0, self.channel.currentIndex())
        if self.data is None:
            return np.full((len(self.ys), len(self.xs)), np.nan)
        if self.layer_view.currentIndex() == 1:
            with quiet():
                return np.nanmean(self.data[:, :, :, ch], axis=0)
        iz = min(self.layer.value(), self.data.shape[0] - 1)
        return self.data[iz, :, :, ch]

    def _redraw(self):
        if not hasattr(self, "canvas"):
            return
        img = self._image()
        names = self._p["axes"] if self._p else {k: self.axis[k].currentText() for k in "XYZ"}
        if self._im is None:
            self._im = self.ax_img.imshow(img, origin="lower", aspect="auto",
                                          extent=pixel_extent(self.xs, self.ys))
            if self._cbar is None:
                self._cbar = self.fig.colorbar(self._im, ax=self.ax_img)
            else:
                self._cbar.update_normal(self._im)
        else:
            self._im.set_data(img)
            self._im.set_extent(pixel_extent(self.xs, self.ys))
        self._im.set_clim(*auto_clim(img))
        if self.layer_view.currentIndex() == 1:
            title = "Mean over Z"
        else:
            iz = min(self.layer.value(), len(self.zs) - 1)
            title = f"Z layer {iz}: {names['Z']} = {self.zs[iz]:.6g}"
        self.ax_img.set_title(f"{self.channel.currentText()}\n{title}", fontsize=9)
        self.ax_img.set_xlabel(names["X"], fontsize=8); self.ax_img.set_ylabel(names["Y"], fontsize=8)
        self.ax_img.tick_params(labelsize=7)

        ix, iy = (min(self._cursor[0], len(self.xs) - 1), min(self._cursor[1], len(self.ys) - 1))
        self.ax_prof.cla()
        if self.data is not None:
            ch = max(0, self.channel.currentIndex())
            self.ax_prof.plot(self.zs, self.data[:, iy, ix, ch], "o-", markersize=3)
        self.ax_prof.set_title(f"Z profile at X={self.xs[ix]:.6g}, Y={self.ys[iy]:.6g}", fontsize=9)
        self.ax_prof.set_xlabel(names["Z"], fontsize=8)
        self.ax_prof.tick_params(labelsize=7)
        self.ax_prof.grid(True, alpha=0.3)
        self.canvas.draw_idle()

    def _on_click(self, event):
        if event.inaxes is not self.ax_img or event.xdata is None:
            return
        ix = int(np.abs(self.xs - event.xdata).argmin())
        iy = int(np.abs(self.ys - event.ydata).argmin())
        self._cursor = (ix, iy)
        self.cursor_lbl.setText(f"Z profile pixel: X={self.xs[ix]:.6g}, Y={self.ys[iy]:.6g}")
        self._redraw()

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
        base = unique_name(folder, self.filename.text().strip() or "scan3d_data")
        self.filename.setText(base)
        txt = os.path.join(folder, base + ".txt")

        def rng(k):
            vals = p["vals"][k]
            return f"{vals[0]:g} to {vals[-1]:g}, {len(vals)} points"

        cols = self.controller.measurement_columns(p["measurement"])
        lines = [
            "3D Scan — white-light microscope (agentic control)",
            f"Date/Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Fast axis: {p['fast']}",
            f"Z axis: {p['axes']['Z']}  ({rng('Z')})",
            f"X axis: {p['axes']['X']}  ({rng('X')})",
            f"Y axis: {p['axes']['Y']}  ({rng('Y')})",
            f"Measurement: {p['measurement']}",
            f"Wait per point (s): {p['wait_s']}   Z reset wait (s): {p['z_reset_s']}",
            f"Align during scan: {p['align']} (every {p['align_n']} XY points)",
        ]
        if GATE_CUT in p["axes"].values():
            lines.append(f"Line cut back gate: {self.bg_start.text()} to {self.bg_end.text()}")
        lines += [
            f"Notes: {self.notes.text()}",
            "",
            *instrument_state_lines(self.controller),
            "",
            f"Data shape: {self.data.shape} (Nz, Ny, Nx, channels); raw cube in {base}.npz",
            "Columns: Z Y X " + " ".join(c.replace(" ", "_") for c in cols),
        ]
        Z, Y, X = np.meshgrid(self.zs, self.ys, self.xs, indexing="ij")
        table = np.column_stack([Z.ravel(), Y.ravel(), X.ravel(), self.data.reshape(-1, N_CH)])
        np.savetxt(txt, table, header=header_text(lines), comments="", fmt="%.10g", encoding="utf-8")
        np.savez_compressed(os.path.join(folder, base + ".npz"),
                            data=self.data, zs=self.zs, ys=self.ys, xs=self.xs)
        self.fig.savefig(os.path.join(folder, base + ".png"), dpi=150)
        self.controller.log(f"3D scan saved: {txt}")
        return txt

    def _save(self):
        try:
            path = self._save_gui()
        except Exception as e:
            QMessageBox.warning(self, "Save", str(e))
            return
        QMessageBox.information(self, "Saved", f"Saved:\n{path}")

    # ── Agent API ────────────────────────────────────────────────────────────

    _TEXT = {"z_start": ("start", "Z"), "z_end": ("end", "Z"), "z_step": ("step", "Z"),
             "x_start": ("start", "X"), "x_end": ("end", "X"), "x_step": ("step", "X"),
             "y_start": ("start", "Y"), "y_end": ("end", "Y"), "y_step": ("step", "Y")}

    def get_settings(self) -> dict:
        def _get():
            s = {"fast_axis": self.fast.currentText(), "fast_axis_options": FAST_MODES,
                 "z_axis": self.axis["Z"].currentText(), "x_axis": self.axis["X"].currentText(),
                 "y_axis": self.axis["Y"].currentText(), "measurement": self.meas.currentText(),
                 "wait_s": self.wait_s.text(), "z_reset_s": self.z_reset_s.text(),
                 "line_cut_bg_start": self.bg_start.text(), "line_cut_bg_end": self.bg_end.text(),
                 "align_enabled": self.align_chk.isChecked(), "align_every_n": self.align_n.text(),
                 "display_channel": self.channel.currentText(),
                 "image_view": self.layer_view.currentText(), "image_view_options": LAYER_VIEWS,
                 "folder": self.folder.text(), "filename": self.filename.text(),
                 "notes": self.notes.text(), "autosave": self.autosave.isChecked(),
                 "size": self.size_lbl.text(), "running": self._busy(),
                 "axes_available": list(self.AXES),
                 "measurements_available": list(self.MEASUREMENTS),
                 "channels_for_measurement": self._channel_names()}
            for key, (field, k) in self._TEXT.items():
                s[key] = getattr(self, field)[k].text()
            return s
        return self._gui.call(_get)

    def apply_settings(self, s: dict) -> list[str]:
        def _apply():
            warnings = []
            combos = {"fast_axis": self.fast, "z_axis": self.axis["Z"], "x_axis": self.axis["X"],
                      "y_axis": self.axis["Y"], "measurement": self.meas,
                      "image_view": self.layer_view}
            for key, combo in combos.items():
                if key in s:
                    idx = combo.findText(str(s[key]))
                    if idx < 0:
                        warnings.append(f"'{s[key]}' is not valid for {key}. Options: "
                                        f"{[combo.itemText(i) for i in range(combo.count())]}")
                    else:
                        combo.setCurrentIndex(idx)
            if "display_channel" in s:
                idx = channel_index(self.channel, s["display_channel"])
                if idx < 0:
                    warnings.append(f"'{s['display_channel']}' is not a channel of this measurement")
                else:
                    self.channel.setCurrentIndex(idx)
            for key, (field, k) in self._TEXT.items():
                if key in s:
                    getattr(self, field)[k].setText(str(s[key]))
            for key, w in (("wait_s", self.wait_s), ("z_reset_s", self.z_reset_s),
                           ("line_cut_bg_start", self.bg_start), ("line_cut_bg_end", self.bg_end),
                           ("align_every_n", self.align_n), ("folder", self.folder),
                           ("filename", self.filename), ("notes", self.notes)):
                if key in s:
                    w.setText(str(s[key]))
            for key, w in (("align_enabled", self.align_chk), ("autosave", self.autosave)):
                if key in s:
                    w.setChecked(bool(s[key]))
            self.controller.scan_signals.activate_tab.emit(TAB_NAME)
            return warnings
        return self._gui.call(_apply)

    def run_scan_blocking(self) -> dict:
        if self._busy():
            return {"error": "A 3D scan is already running"}
        try:
            p = self._gui.call(self._collect)
        except Exception as e:
            return {"error": str(e)}
        self._thread = threading.current_thread()
        try:
            aborted, msg = self._run(p)
        finally:
            self._thread = None
        self._gui.call(lambda: None)            # let queued points land
        ch = self._gui.call(lambda: max(0, self.channel.currentIndex()))
        vals = self.data[:, :, :, ch] if self.data is not None else np.array([])
        vals = vals[np.isfinite(vals)]
        stats = {"message": msg, "aborted": aborted,
                 "nz": len(self.zs), "ny": len(self.ys), "nx": len(self.xs),
                 "channel": self._gui.call(self.channel.currentText),
                 "min": float(f"{vals.min():.6g}") if vals.size else None,
                 "max": float(f"{vals.max():.6g}") if vals.size else None,
                 "mean": float(f"{vals.mean():.6g}") if vals.size else None}
        png = self._gui.call(lambda: figure_png_b64(self.fig))
        return {"stats": stats, "png_b64": png}
