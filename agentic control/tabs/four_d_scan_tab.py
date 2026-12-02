# tabs/four_d_scan_tab.py
"""
4D scan — a spatial map where every spatial pixel holds a full inner 2D scan.

  outer : X, Y   (usually 'X pos (µm)' / 'Y pos (µm)', the spatial map)
  inner : A, B   (any two axes, e.g. 'Delay time (ps)' and 'Waveplate angle (°)')

Data cube: (repeats, Ny, Nx, Nb, Na, 9 channels).

Display:
  left  — spatial map; each pixel is its inner 2D scan reduced to one number
          (mean / max / min / peak-to-peak / std / value at one (A, B) index)
  right — the inner 2D scan of one pixel: the live one, or click the map

Saved files:
  <name>.txt  columns  Scan_Number  Y  X  B  A  data1 … data9 ('#' header with
              the full instrument state; np.loadtxt(comments="#") reads it)
  <name>.npz  data (repeats, Ny, Nx, Nb, Na, 9), ys, xs, bs, as_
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
    QFileDialog, QScrollArea, QFrame,
)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

from controller import N_CH, counts_as_scan
from drivers.Keithley2400 import GateCurrentLimit
from helpers.scan_common import (
    GATE_CUT, GuiCaller, auto_clim, axis_values, channel_index, compact_controls, figure_png_b64,
    header_text, interleave_order, pixel_extent, quiet, second_values, unique_name,
)
from helpers.state_header import instrument_state_lines

TAB_NAME = "4D Scan"
REDUCTIONS = ["mean", "max", "min", "peak-to-peak", "std", "at (A idx, B idx)"]
ALIGN_BASES = ["spatial pixels", "inner points"]


class FourDScanTab(QWidget):
    point_sig    = pyqtSignal(int, int, int, int, int, object)   # rep, iy, ix, ib, ia, values
    pixel_sig    = pyqtSignal(int, int, int)                     # rep, iy, ix finished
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
        self.data: np.ndarray | None = None        # (reps, Ny, Nx, Nb, Na, N_CH)
        self.xs = np.arange(3.0); self.ys = np.arange(3.0)
        self.as_ = np.arange(3.0); self.bs = np.arange(3.0)
        self._p: dict | None = None
        self._rep = 0
        self._live = (0, 0)                          # (ix, iy) being scanned
        self._sel = (0, 0)                           # (ix, iy) shown on the right

        dv = QDoubleValidator(-1e300, 1e300, 9, self)
        dv_pos = QDoubleValidator(0.0, 1e300, 9, self)
        iv = QIntValidator(0, 10**9, self)

        # ── Axes ─────────────────────────────────────────────────────────────
        self.axis, self.start, self.end, self.step = {}, {}, {}, {}
        defaults = {"X": ("X pos (µm)", "0", "4", "1"), "Y": ("Y pos (µm)", "0", "4", "1"),
                    "A": ("Delay time (ps)", "-5", "20", "5"), "B": ("dummy", "0", "1", "1")}

        def axis_rows(form, keys):
            for k in keys:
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
                form.addRow(f"{k} axis:", c)
                form.addRow("  start / end / step:", row)

        sp_box = QGroupBox("Spatial (outer) axes")
        sf = QFormLayout(sp_box)
        self.spatial_fast = QComboBox(); self.spatial_fast.addItems(["X fast", "Y fast"])
        sf.addRow("Spatial fast axis:", self.spatial_fast)
        axis_rows(sf, "XY")

        in_box = QGroupBox("Inner 2D scan at every pixel")
        inf = QFormLayout(in_box)
        self.inner_fast = QComboBox(); self.inner_fast.addItems(["A fast", "B fast"])
        inf.addRow("Inner fast axis:", self.inner_fast)
        axis_rows(inf, "AB")
        self.inter_a = QCheckBox("Interleave A"); self.inter_b = QCheckBox("Interleave B")
        for chk in (self.inter_a, self.inter_b):
            chk.setToolTip("Measure every other point on the way out, then the skipped ones "
                           "on the way back (-3,-1,1,3,2,0,-2). Data stays in axis order.")
        irow = QHBoxLayout(); irow.addWidget(self.inter_a); irow.addWidget(self.inter_b)
        inf.addRow(irow)
        self.meas = QComboBox(); self.meas.addItems(self.MEASUREMENTS)
        inf.addRow("Measurement:", self.meas)
        self.bg_start = QLineEdit("0"); self.bg_start.setValidator(dv)
        self.bg_end = QLineEdit("0"); self.bg_end.setValidator(dv)
        bg_row = QHBoxLayout(); bg_row.addWidget(self.bg_start); bg_row.addWidget(self.bg_end)
        inf.addRow("Line cut BG start : end:", bg_row)

        # ── Timing / repeats / alignment ─────────────────────────────────────
        run_box = QGroupBox("Timing / repeats / alignment")
        rf = QFormLayout(run_box)
        self.wait_s = QLineEdit("0.5"); self.wait_s.setValidator(dv_pos)
        self.reset_s = QLineEdit("0"); self.reset_s.setValidator(dv_pos)
        self.reset_s.setToolTip("Extra wait after the inner axes return to their start at each pixel.")
        self.repeats = QLineEdit("1"); self.repeats.setValidator(QIntValidator(1, 100000, self))
        self.align_chk = QCheckBox("Align during scan")
        self.align_n = QLineEdit("10"); self.align_n.setValidator(QIntValidator(1, 10**9, self))
        self.align_basis = QComboBox(); self.align_basis.addItems(ALIGN_BASES)
        rf.addRow("Wait per point (s):", self.wait_s)
        rf.addRow("Inner reset wait (s):", self.reset_s)
        rf.addRow("Repeats (averages):", self.repeats)
        rf.addRow(self.align_chk)
        arow = QHBoxLayout(); arow.addWidget(self.align_n); arow.addWidget(self.align_basis)
        rf.addRow("Align every N:", arow)

        # ── Display ──────────────────────────────────────────────────────────
        disp_box = QGroupBox("Display")
        df = QFormLayout(disp_box)
        self.channel = QComboBox()
        self.reduction = QComboBox(); self.reduction.addItems(REDUCTIONS)
        self.pick_a = QLineEdit("0"); self.pick_a.setValidator(iv)
        self.pick_b = QLineEdit("0"); self.pick_b.setValidator(iv)
        prow = QHBoxLayout(); prow.addWidget(self.pick_a); prow.addWidget(self.pick_b)
        self.show_avg = QCheckBox("Show average of repeats"); self.show_avg.setChecked(True)
        self.follow = QCheckBox("Follow live pixel"); self.follow.setChecked(True)
        df.addRow("Channel:", self.channel)
        df.addRow("Map reduction:", self.reduction)
        df.addRow("  A idx, B idx:", prow)
        df.addRow(self.show_avg)
        df.addRow(self.follow)

        # ── Save ─────────────────────────────────────────────────────────────
        save_box = QGroupBox("File saving")
        sg = QGridLayout(save_box)
        self.folder = QLineEdit(os.path.expanduser("~/four_d_scans"))
        self.filename = QLineEdit("scan4d_data")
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
        self.size_lbl = QLabel(); self.size_lbl.setWordWrap(True)
        self.progress_lbl = QLabel("–")
        self.status_lbl = QLabel("Idle."); self.status_lbl.setWordWrap(True)

        ctrl_w = QWidget(); ctrl = QVBoxLayout(ctrl_w)
        for w in (sp_box, in_box, run_box, disp_box, save_box):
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
        self.ax_map, self.ax_inner = self.fig.subplots(1, 2)
        self._im = {"map": None, "inner": None}
        self._cbar = {"map": None, "inner": None}
        self.canvas = FigureCanvas(self.fig)
        self.canvas.mpl_connect("button_press_event", self._on_click)

        outer = QHBoxLayout(self)
        outer.addWidget(scroll, 0)
        outer.addWidget(self.canvas, 1)

        # ── Signals ──────────────────────────────────────────────────────────
        self.meas.currentIndexChanged.connect(self._refresh_channels)
        for w in (self.channel, self.reduction):
            w.currentIndexChanged.connect(self._redraw)
        for w in (self.show_avg, self.follow):
            w.stateChanged.connect(self._on_follow_or_avg)
        for w in (self.pick_a, self.pick_b):
            w.editingFinished.connect(self._redraw)
        for k in "XYAB":
            for w in (self.start[k], self.end[k], self.step[k]):
                w.textChanged.connect(self._update_size)
        for w in (self.wait_s, self.repeats):
            w.textChanged.connect(self._update_size)
        self.point_sig.connect(self._on_point, Qt.ConnectionType.QueuedConnection)
        self.pixel_sig.connect(self._on_pixel, Qt.ConnectionType.QueuedConnection)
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
            n = {k: len(self._values(k)) for k in "XYAB"}
            reps = max(1, int(self.repeats.text() or 1))
            total = n["X"] * n["Y"] * n["A"] * n["B"] * reps
            t = total * float(self.wait_s.text() or 0)
            self.size_lbl.setText(f"{n['X']}×{n['Y']} pixels × {n['A']}×{n['B']} inner × {reps} "
                                  f"= {total} points (≥ {t / 3600:.2f} h of waiting)")
        except Exception:
            self.size_lbl.setText("Range not valid yet.")

    def _collect(self) -> dict:
        names = {k: self.axis[k].currentText() for k in "XYAB"}
        if any(n not in self.AXES for n in names.values()):
            raise ValueError("Choose all four axes.")
        if self.meas.currentText() not in self.MEASUREMENTS:
            raise ValueError("Choose a measurement.")
        try:
            vals = {k: self._values(k) for k in "XYAB"}
            bg0, bg1 = float(self.bg_start.text()), float(self.bg_end.text())
            p = {"wait_s": max(0.0, float(self.wait_s.text())),
                 "reset_s": max(0.0, float(self.reset_s.text())),
                 "repeats": int(self.repeats.text()),
                 "align_n": max(1, int(self.align_n.text()))}
        except ValueError as e:
            raise ValueError(f"Range / timing values are not valid: {e}")
        if p["repeats"] < 1:
            raise ValueError("Repeats must be at least 1.")
        for k in "XYAB":                                 # e.g. Z above the max height
            self.controller.validate_axis_values(names[k], vals[k])
        p.update({
            "axes": names, "vals": vals,
            "vals2": {k: second_values(names[k], vals[k], bg0, bg1) for k in "XYAB"},
            "spatial_fast": self.spatial_fast.currentText()[0],
            "inner_fast": self.inner_fast.currentText()[0],
            "interleave_a": self.inter_a.isChecked(), "interleave_b": self.inter_b.isChecked(),
            "measurement": self.meas.currentText(),
            "align": self.align_chk.isChecked(),
            "align_on_inner": self.align_basis.currentIndex() == 1,
        })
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
        set_ = {k: self.AXES[p["axes"][k]] for k in "XYAB"}
        v, v2 = p["vals"], p["vals2"]
        measure = self.MEASUREMENTS[p["measurement"]]
        last = {}

        def move(k, i):
            if last.get(k) != i:
                set_[k](float(v[k][i]), v2[k][i], abort)
                last[k] = i

        def align():
            res = self.alignment_tab.run_alignment_blocking(False, stop_flag=self._stop)
            self.controller.scan_signals.activate_tab.emit(TAB_NAME)
            if "error" in res and not abort():
                self.controller.log(f"Alignment during 4D scan failed: {res['error']} — continuing")
            last.clear()

        def xy():
            nx, ny = len(v["X"]), len(v["Y"])
            if p["spatial_fast"] == "X":
                return [(ix, iy) for iy in range(ny) for ix in range(nx)]
            return [(ix, iy) for ix in range(nx) for iy in range(ny)]

        a_ord = interleave_order(len(v["A"])) if p["interleave_a"] else list(range(len(v["A"])))
        b_ord = interleave_order(len(v["B"])) if p["interleave_b"] else list(range(len(v["B"])))
        if p["inner_fast"] == "A":
            inner = [(ia, ib) for ib in b_ord for ia in a_ord]
        else:
            inner = [(ia, ib) for ia in a_ord for ib in b_ord]
        can_align = p["align"] and self.alignment_tab is not None

        self.started_sig.emit(p)
        self.controller.log(
            f"4D scan: X={p['axes']['X']} Y={p['axes']['Y']} A={p['axes']['A']} "
            f"B={p['axes']['B']} {len(v['X'])}x{len(v['Y'])}x{len(v['A'])}x{len(v['B'])} "
            f"x{p['repeats']} meas={p['measurement']}")
        aborted, msg = False, "4D scan complete."
        try:
            for rep in range(p["repeats"]):
                pixel = inner_count = 0
                for ix, iy in xy():
                    if abort():
                        break
                    if can_align and not p["align_on_inner"] and pixel % p["align_n"] == 0:
                        align()
                    inner_slow = "B" if p["inner_fast"] == "A" else "A"
                    spatial_slow = "Y" if p["spatial_fast"] == "X" else "X"
                    idx = {"X": ix, "Y": iy}
                    move(spatial_slow, idx[spatial_slow])
                    move(p["spatial_fast"], idx[p["spatial_fast"]])
                    first = True
                    for ia, ib in inner:
                        if abort():
                            break
                        if can_align and p["align_on_inner"] and inner_count % p["align_n"] == 0:
                            align()
                            move("Y", iy); move("X", ix)
                        inner_count += 1
                        ii = {"A": ia, "B": ib}
                        move(inner_slow, ii[inner_slow])
                        move(p["inner_fast"], ii[p["inner_fast"]])
                        if first and p["reset_s"]:
                            time.sleep(p["reset_s"])
                        first = False
                        if p["wait_s"]:
                            time.sleep(p["wait_s"])
                        if abort():
                            break
                        vals = [float(x) if x is not None else math.nan
                                for x in measure(p["wait_s"], abort)]
                        self.point_sig.emit(rep, iy, ix, ib, ia,
                                            tuple((vals + [math.nan] * N_CH)[:N_CH]))
                    if abort():
                        break
                    pixel += 1
                    self.pixel_sig.emit(rep, iy, ix)
                if abort():
                    break
            if abort():
                aborted, msg = True, "Scan stopped by user."
        except GateCurrentLimit as e:
            aborted, msg = True, f"Scan stopped: {e}"
        except Exception as e:
            aborted, msg = True, f"Scan error: {type(e).__name__}: {e}"
        self.controller.save_state()
        self.controller.log(f"4D scan finished: {msg}")
        self.finished_sig.emit(aborted, msg)
        return aborted, msg

    # ── Live display (GUI thread) ────────────────────────────────────────────

    def _on_started(self, p):
        self._p = p
        self.xs, self.ys, self.as_, self.bs = (np.asarray(p["vals"][k], float) for k in "XYAB")
        self.data = np.full((p["repeats"], len(self.ys), len(self.xs), len(self.bs),
                             len(self.as_), N_CH), np.nan)
        self._rep, self._live, self._sel = 0, (0, 0), (0, 0)
        # The images are reused (set_data) rather than recreated: a colour bar
        # only follows the colour limits of the image it was created with.
        self.start_btn.setEnabled(False); self.stop_btn.setEnabled(True)
        self.status_lbl.setText("Scanning…")
        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
        self._redraw()

    def _on_point(self, rep, iy, ix, ib, ia, vals):
        if self.data is None:
            return
        self.data[rep, iy, ix, ib, ia, :] = vals
        self._rep, self._live = rep, (ix, iy)
        if self.follow.isChecked():
            self._sel = (ix, iy)
        self.progress_lbl.setText(
            f"Repeat {rep + 1}/{self.data.shape[0]} · pixel X {ix + 1}/{len(self.xs)}, "
            f"Y {iy + 1}/{len(self.ys)} · inner A {ia + 1}/{len(self.as_)}, B {ib + 1}/{len(self.bs)}")
        self._redraw(spatial=False)          # the map only changes when a pixel finishes

    def _on_pixel(self, rep, iy, ix):
        self._redraw()

    def _on_follow_or_avg(self, *_):
        if self.follow.isChecked():
            self._sel = self._live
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

    def _cube(self) -> np.ndarray:
        """(Ny, Nx, Nb, Na) for the selected channel: this repeat, or the average so far."""
        ch = max(0, self.channel.currentIndex())
        if self.data is None:
            return np.full((len(self.ys), len(self.xs), len(self.bs), len(self.as_)), np.nan)
        rep = min(self._rep, self.data.shape[0] - 1)
        if self.show_avg.isChecked():
            with quiet():
                return np.nanmean(self.data[: rep + 1, ..., ch], axis=0)
        return self.data[rep, ..., ch]

    def _map(self, cube) -> np.ndarray:
        mode = self.reduction.currentText()
        with quiet():
            if mode == "mean":
                return np.nanmean(cube, axis=(2, 3))
            if mode == "max":
                return np.nanmax(cube, axis=(2, 3))
            if mode == "min":
                return np.nanmin(cube, axis=(2, 3))
            if mode == "peak-to-peak":
                return np.nanmax(cube, axis=(2, 3)) - np.nanmin(cube, axis=(2, 3))
            if mode == "std":
                return np.nanstd(cube, axis=(2, 3))
        try:
            ia = max(0, min(cube.shape[3] - 1, int(self.pick_a.text())))
            ib = max(0, min(cube.shape[2] - 1, int(self.pick_b.text())))
        except ValueError:
            ia = ib = 0
        return cube[:, :, ib, ia]

    def _draw(self, key, ax, img, xs, ys, xlabel, ylabel, title, clabel):
        if self._im[key] is None:
            self._im[key] = ax.imshow(img, origin="lower", aspect="auto", extent=pixel_extent(xs, ys))
            if self._cbar[key] is None:
                self._cbar[key] = self.fig.colorbar(self._im[key], ax=ax)
            else:
                self._cbar[key].update_normal(self._im[key])
        else:
            self._im[key].set_data(img)
            self._im[key].set_extent(pixel_extent(xs, ys))
        self._im[key].set_clim(*auto_clim(img))
        self._cbar[key].set_label(clabel, fontsize=8)
        ax.set_title(title, fontsize=9)
        ax.set_xlabel(xlabel, fontsize=8); ax.set_ylabel(ylabel, fontsize=8)
        ax.tick_params(labelsize=7)

    def _redraw(self, spatial: bool = True):
        if not hasattr(self, "canvas"):
            return
        names = self._p["axes"] if self._p else {k: self.axis[k].currentText() for k in "XYAB"}
        cube = self._cube()
        ch_name = self.channel.currentText()
        if spatial:
            self._draw("map", self.ax_map, self._map(cube), self.xs, self.ys, names["X"], names["Y"],
                       f"Spatial map ({self.reduction.currentText()})", ch_name)
        ix = min(self._sel[0], len(self.xs) - 1)
        iy = min(self._sel[1], len(self.ys) - 1)
        self._draw("inner", self.ax_inner, cube[iy, ix], self.as_, self.bs, names["A"], names["B"],
                   f"Inner scan at X={self.xs[ix]:.6g}, Y={self.ys[iy]:.6g}", ch_name)
        self.canvas.draw_idle()

    def _on_click(self, event):
        if event.inaxes is not self.ax_map or event.xdata is None:
            return
        self.follow.setChecked(False)
        self._sel = (int(np.abs(self.xs - event.xdata).argmin()),
                     int(np.abs(self.ys - event.ydata).argmin()))
        self._redraw(spatial=False)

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
        base = unique_name(folder, self.filename.text().strip() or "scan4d_data")
        self.filename.setText(base)
        txt = os.path.join(folder, base + ".txt")

        def rng(k):
            vals = p["vals"][k]
            inter = "  [interleaved]" if p.get(f"interleave_{k.lower()}") else ""
            return f"{p['axes'][k]}: {vals[0]:g} to {vals[-1]:g}, {len(vals)} points{inter}"

        cols = self.controller.measurement_columns(p["measurement"])
        lines = [
            "4D Scan — white-light microscope (agentic control)",
            "Spatial map (X, Y) with an inner 2D scan (A, B) at every pixel",
            f"Date/Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Spatial fast axis: {p['spatial_fast']}   Inner fast axis: {p['inner_fast']}",
            f"X axis {rng('X')}", f"Y axis {rng('Y')}", f"A axis {rng('A')}", f"B axis {rng('B')}",
            f"Measurement: {p['measurement']}",
            f"Wait per point (s): {p['wait_s']}   Inner reset wait (s): {p['reset_s']}",
            f"Repeats: {p['repeats']}",
            f"Align during scan: {p['align']} (every {p['align_n']} "
            f"{'inner points' if p['align_on_inner'] else 'spatial pixels'})",
        ]
        if GATE_CUT in p["axes"].values():
            lines.append(f"Line cut back gate: {self.bg_start.text()} to {self.bg_end.text()}")
        lines += [
            f"Notes: {self.notes.text()}",
            "",
            *instrument_state_lines(self.controller),
            "",
            f"Data shape: {self.data.shape} (repeats, Ny, Nx, Nb, Na, channels); "
            f"raw cube in {base}.npz",
            "Columns: Scan_Number Y X B A " + " ".join(c.replace(" ", "_") for c in cols),
        ]
        S, Y, X, B, A = np.meshgrid(np.arange(self.data.shape[0]), self.ys, self.xs, self.bs,
                                    self.as_, indexing="ij")
        table = np.column_stack([S.ravel(), Y.ravel(), X.ravel(), B.ravel(), A.ravel(),
                                 self.data.reshape(-1, N_CH)])
        np.savetxt(txt, table, header=header_text(lines), comments="", fmt="%.10g", encoding="utf-8")
        np.savez_compressed(os.path.join(folder, base + ".npz"), data=self.data,
                            ys=self.ys, xs=self.xs, bs=self.bs, as_=self.as_)
        self.fig.savefig(os.path.join(folder, base + ".png"), dpi=150)
        self.controller.log(f"4D scan saved: {txt}")
        return txt

    def _save(self):
        try:
            path = self._save_gui()
        except Exception as e:
            QMessageBox.warning(self, "Save", str(e))
            return
        QMessageBox.information(self, "Saved", f"Saved:\n{path}")

    # ── Agent API ────────────────────────────────────────────────────────────

    _TEXT = {f"{k.lower()}_{f}": (f, k) for k in "XYAB" for f in ("start", "end", "step")}
    _COMBOS = ("spatial_fast_axis", "inner_fast_axis", "x_axis", "y_axis", "a_axis", "b_axis",
               "measurement", "map_reduction", "align_basis")

    def _combo(self, key):
        return {"spatial_fast_axis": self.spatial_fast, "inner_fast_axis": self.inner_fast,
                "x_axis": self.axis["X"], "y_axis": self.axis["Y"], "a_axis": self.axis["A"],
                "b_axis": self.axis["B"], "measurement": self.meas,
                "map_reduction": self.reduction, "align_basis": self.align_basis}[key]

    _FIELDS = {"wait_s": "wait_s", "inner_reset_s": "reset_s", "repeats": "repeats",
               "align_every_n": "align_n", "pick_a_index": "pick_a", "pick_b_index": "pick_b",
               "line_cut_bg_start": "bg_start", "line_cut_bg_end": "bg_end",
               "folder": "folder", "filename": "filename", "notes": "notes"}
    _CHECKS = {"interleave_a": "inter_a", "interleave_b": "inter_b", "align_enabled": "align_chk",
               "show_average": "show_avg", "follow_live_pixel": "follow", "autosave": "autosave"}

    def get_settings(self) -> dict:
        def _get():
            s = {k: self._combo(k).currentText() for k in self._COMBOS}
            s.update({k: getattr(self, f)[ax].text() for k, (f, ax) in self._TEXT.items()})
            s.update({k: getattr(self, f).text() for k, f in self._FIELDS.items()})
            s.update({k: getattr(self, f).isChecked() for k, f in self._CHECKS.items()})
            s.update({"display_channel": self.channel.currentText(),
                      "size": self.size_lbl.text(), "running": self._busy(),
                      "axes_available": list(self.AXES),
                      "measurements_available": list(self.MEASUREMENTS),
                      "channels_for_measurement": self._channel_names(),
                      "map_reductions_available": REDUCTIONS,
                      "align_basis_options": ALIGN_BASES})
            return s
        return self._gui.call(_get)

    def apply_settings(self, s: dict) -> list[str]:
        def _apply():
            warnings = []
            for key in self._COMBOS:
                if key in s:
                    combo = self._combo(key)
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
            for k, (f, ax) in self._TEXT.items():
                if k in s:
                    getattr(self, f)[ax].setText(str(s[k]))
            for k, f in self._FIELDS.items():
                if k in s:
                    getattr(self, f).setText(str(s[k]))
            for k, f in self._CHECKS.items():
                if k in s:
                    getattr(self, f).setChecked(bool(s[k]))
            self.controller.scan_signals.activate_tab.emit(TAB_NAME)
            return warnings
        return self._gui.call(_apply)

    def run_scan_blocking(self) -> dict:
        if self._busy():
            return {"error": "A 4D scan is already running"}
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
        vals = self.data[..., ch] if self.data is not None else np.array([])
        vals = vals[np.isfinite(vals)]
        stats = {"message": msg, "aborted": aborted,
                 "nx": len(self.xs), "ny": len(self.ys), "na": len(self.as_), "nb": len(self.bs),
                 "repeats": int(p["repeats"]),
                 "channel": self._gui.call(self.channel.currentText),
                 "min": float(f"{vals.min():.6g}") if vals.size else None,
                 "max": float(f"{vals.max():.6g}") if vals.size else None,
                 "mean": float(f"{vals.mean():.6g}") if vals.size else None}
        png = self._gui.call(lambda: figure_png_b64(self.fig))
        return {"stats": stats, "png_b64": png}
