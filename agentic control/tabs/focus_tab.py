# tabs/focus_tab.py
"""
Find Focus — the new microscope's focus routine, using this microscope's
stage-based line cuts.

At each Z height a line cut is taken across an edge (e.g. an electrode edge)
the same way the alignment routine does it: the stage is sent to the start of
the cut, then one ESP301 axis is sent to the end at a slow speed while its
position is polled continuously and the lock-in is read at every poll. A
sigmoid is fitted to the cut; the spot size is the 25 %–75 % edge width.

  1. rough search: Z start, Z start + step, … (N rough heights)
  2. fine search: N fine heights centred on the best rough height
  3. Z goes back to the start and then up to the best height (always
     approaching from the same side, to cancel backlash)

Every Z move goes through the controller, so the Z max height is enforced;
a search that would go above it is refused before anything moves.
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
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QGridLayout, QGroupBox, QPushButton,
    QLineEdit, QLabel, QComboBox, QMessageBox, QFileDialog, QScrollArea, QFrame,
)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
from scipy.optimize import curve_fit

from controller import ZLimitError, counts_as_scan
from drivers.ESP301 import x_um_to_raw, y_um_to_raw, x_raw_to_um, y_raw_to_um, X_SCALE, Y_SCALE
from helpers.scan_common import GuiCaller, compact_controls, figure_png_b64, header_text, unique_name
from helpers.state_header import instrument_state_lines

TAB_NAME = "Find Focus"
# Direction of the line cut from its start point; first two characters are the key.
CUT_DIRECTIONS = ["+X (right)", "-X (left)", "+Y (up)", "-Y (down)"]


def _sigmoid(x, x0, w, a, b):
    return a + b / (1.0 + np.exp(-(np.asarray(x, float) - x0) / w))


def fit_edge(x, y):
    """Fit one edge (rising or falling). Returns (spot_size, fit dict) or (None, None).

    spot size = distance between the 25 % and 75 % points = 2·w·ln 3.
    """
    x, y = np.asarray(x, float), np.asarray(y, float)
    m = np.isfinite(x) & np.isfinite(y)
    if m.sum() < 5:
        return None, None
    order = np.argsort(x[m])            # -X / -Y cuts are measured in decreasing position
    xc, yc = x[m][order], y[m][order]
    span = float(xc.max() - xc.min())
    if span <= 0:
        return None, None
    rising = yc[-max(1, len(yc) // 5):].mean() >= yc[: max(1, len(yc) // 5)].mean()
    lo, hi = float(yc.min()), float(yc.max())
    p0 = [float(xc[np.argmin(np.abs(yc - (lo + hi) / 2))]), span / 10,
          lo if rising else hi, (hi - lo) if rising else (lo - hi)]
    bounds = ([xc.min() - span, span * 1e-4, -np.inf, -np.inf],
              [xc.max() + span, span * 2, np.inf, np.inf])
    try:
        popt, _ = curve_fit(_sigmoid, xc, yc, p0=p0, bounds=bounds, maxfev=5000)
    except Exception:
        return None, None
    x0, w, a, b = popt
    spot = 2 * w * math.log(3)
    return spot, {"x0": x0, "w": w, "a": a, "b": b, "spot": spot}


class FocusTab(QWidget):
    trace_sig  = pyqtSignal(str, float, object, object)            # stage, z, xs, rs (live)
    cut_sig    = pyqtSignal(str, float, object, object, object)    # stage, z, xs, rs, fit|None
    height_sig = pyqtSignal(str, float, object)                    # stage, z, spot|None
    started_sig  = pyqtSignal()
    finished_sig = pyqtSignal(bool, str)
    status_sig   = pyqtSignal(str)

    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.state = controller.state
        self.esp = controller.get_instrument("ESP")
        self.lockins = controller.get_instrument("Lockins")
        self.has_z = controller.get_instrument("ZStage") is not None
        self._gui = GuiCaller(self)
        self._stop = [False]
        self._thread: threading.Thread | None = None
        self.heights: list[tuple[str, float, float | None]] = []
        self.result: dict | None = None
        st = self.state.settings
        dv = QDoubleValidator(-1e9, 1e9, 6, self)
        dv_pos = QDoubleValidator(0.0, 1e9, 6, self)
        iv = QIntValidator(1, 1000, self)

        cut_box = QGroupBox("Line cut (stage, like the alignment cuts)")
        cf = QFormLayout(cut_box)
        self.cut_dir = QComboBox(); self.cut_dir.addItems(CUT_DIRECTIONS)
        self.cut_dir.setToolTip("Which way the stage moves during the cut, from the start point. "
                                "Right/left/up/down as in the alignment cuts (+X is right, +Y is up).")
        self.x0 = QLineEdit(f"{float(st.get('x_pos_um', 0)):g}"); self.x0.setValidator(dv)
        self.y0 = QLineEdit(f"{float(st.get('y_pos_um', 0)):g}"); self.y0.setValidator(dv)
        self.dist = QLineEdit("10"); self.dist.setValidator(dv_pos)
        self.dist.setToolTip("Cut length in µm, in the chosen direction.")
        self.speed = QLineEdit("0.85"); self.speed.setValidator(dv_pos)
        self.speed.setToolTip("Stage speed during the cut (µm/s). The alignment cuts use about "
                              "0.85 µm/s (X 0.005, Y 0.0033 ESP units/s).")
        self.signal = QComboBox()
        if self.lockins is not None:
            for n in self.lockins.present:
                self.signal.addItems([f"Lock-in {n} X", f"Lock-in {n} R"])
        cf.addRow("Cut direction:", self.cut_dir)
        cf.addRow("Start X (µm):", self.x0)
        cf.addRow("Start Y (µm):", self.y0)
        cf.addRow("Cut length (µm):", self.dist)
        cf.addRow("Cut speed (µm/s):", self.speed)
        cf.addRow("Signal:", self.signal)

        z_box = QGroupBox("Z search (mm)")
        zf = QFormLayout(z_box)
        self.z_start = QLineEdit(f"{float(st.get('z_pos_mm', 0)):g}"); self.z_start.setValidator(dv)
        self.n_rough = QLineEdit("5"); self.n_rough.setValidator(iv)
        self.rough_step = QLineEdit("0.05"); self.rough_step.setValidator(dv)
        self.n_fine = QLineEdit("5"); self.n_fine.setValidator(iv)
        self.fine_step = QLineEdit("0.01"); self.fine_step.setValidator(dv)
        self.settle_s = QLineEdit("0.5"); self.settle_s.setValidator(dv_pos)
        zf.addRow("Z start:", self.z_start)
        zf.addRow("# rough heights:", self.n_rough)
        zf.addRow("Rough step:", self.rough_step)
        zf.addRow("# fine heights:", self.n_fine)
        zf.addRow("Fine step:", self.fine_step)
        zf.addRow("Wait after Z move (s):", self.settle_s)
        self.zmax_lbl = QLabel(); zf.addRow(self.zmax_lbl)

        save_box = QGroupBox("Save")
        sg = QGridLayout(save_box)
        self.folder = QLineEdit(os.path.expanduser("~/focus"))
        self.filename = QLineEdit("focus")
        browse = QPushButton("Browse…"); browse.clicked.connect(self._browse)
        save_btn = QPushButton("Save"); save_btn.clicked.connect(self._save)
        sg.addWidget(QLabel("Folder:"), 0, 0); sg.addWidget(self.folder, 0, 1); sg.addWidget(browse, 0, 2)
        sg.addWidget(QLabel("File:"), 1, 0); sg.addWidget(self.filename, 1, 1); sg.addWidget(save_btn, 1, 2)

        self.start_btn = QPushButton("Find focus"); self.start_btn.clicked.connect(self._start)
        self.stop_btn = QPushButton("Stop"); self.stop_btn.clicked.connect(self.stop)
        self.stop_btn.setEnabled(False)
        btns = QHBoxLayout(); btns.addWidget(self.start_btn); btns.addWidget(self.stop_btn)
        self.status_lbl = QLabel("Idle." if self.esp and self.lockins and self.has_z else
                                 "Needs the ESP301, a lock-in and the Z stage — not all connected.")
        self.status_lbl.setWordWrap(True)
        self.result_lbl = QLabel(""); self.result_lbl.setWordWrap(True)
        self.result_lbl.setStyleSheet("font-weight:bold; color:#1e8449;")

        ctrl_w = QWidget(); ctrl = QVBoxLayout(ctrl_w)
        for w in (cut_box, z_box, save_box):
            ctrl.addWidget(w)
        ctrl.addLayout(btns)
        ctrl.addWidget(self.status_lbl); ctrl.addWidget(self.result_lbl)
        ctrl.addStretch(1)
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(ctrl_w)
        compact_controls(scroll, ctrl_w, max_width=420)

        self.fig = Figure(figsize=(8, 7), tight_layout=True, facecolor="#f5f5f5")
        self.ax_cut, self.ax_z = self.fig.subplots(2, 1)
        self.canvas = FigureCanvas(self.fig)

        outer = QHBoxLayout(self)
        outer.addWidget(scroll, 0)
        outer.addWidget(self.canvas, 1)

        self.trace_sig.connect(self._on_trace, Qt.ConnectionType.QueuedConnection)
        self.cut_sig.connect(self._on_cut, Qt.ConnectionType.QueuedConnection)
        self.height_sig.connect(self._on_height, Qt.ConnectionType.QueuedConnection)
        self.started_sig.connect(self._on_started, Qt.ConnectionType.QueuedConnection)
        self.finished_sig.connect(self._on_finished, Qt.ConnectionType.QueuedConnection)
        self.status_sig.connect(self.status_lbl.setText, Qt.ConnectionType.QueuedConnection)
        controller.scan_signals.stop_all.connect(self.stop, Qt.ConnectionType.DirectConnection)
        self._draw_cut("", math.nan, [], [], None)
        self._draw_z()

    def showEvent(self, event):
        super().showEvent(event)
        self.zmax_lbl.setText(f"Z max height: {self.controller.z_max():g} mm")

    # ── Parameters ───────────────────────────────────────────────────────────

    def _collect(self) -> dict:
        if self.esp is None or self.lockins is None or not self.has_z:
            raise ValueError("Find focus needs the ESP301 stage, a lock-in and the Z stage.")
        if not self.signal.currentText():
            raise ValueError("No lock-in signal available.")
        try:
            direction = self.cut_dir.currentText()
            p = {"direction": direction, "axis": direction[1],          # "X" or "Y"
                 "sign": -1.0 if direction.startswith("-") else 1.0,
                 "x0": float(self.x0.text()),
                 "y0": float(self.y0.text()), "dist": abs(float(self.dist.text())),
                 "speed": float(self.speed.text()), "signal": self.signal.currentText(),
                 "z_start": float(self.z_start.text()), "n_rough": int(self.n_rough.text()),
                 "rough_step": float(self.rough_step.text()), "n_fine": int(self.n_fine.text()),
                 "fine_step": float(self.fine_step.text()), "settle_s": max(0.0, float(self.settle_s.text()))}
        except ValueError as e:
            raise ValueError(f"Focus settings are not valid numbers: {e}")
        if p["dist"] == 0 or p["speed"] <= 0:
            raise ValueError("Cut length and speed must be greater than 0.")
        if p["n_rough"] < 1 or p["n_fine"] < 1:
            raise ValueError("Need at least one rough and one fine height.")
        # Highest Z the search could reach: top rough height + half the fine span.
        rough = [p["z_start"] + i * p["rough_step"] for i in range(p["n_rough"])]
        half = (p["n_fine"] - 1) // 2
        reach = [min(rough) - half * abs(p["fine_step"]),
                 max(rough) + (p["n_fine"] - 1 - half) * abs(p["fine_step"])]
        if min(reach) < 0:
            raise ValueError(f"The search would go down to Z = {min(reach):g} mm, below 0.")
        self.controller.validate_axis_values("Z pos (mm)", rough + reach)
        return p

    def _reader(self, signal: str):
        n = int(signal.split()[1])
        if signal.endswith(" R"):
            return lambda: self.lockins.read_r(n)
        return lambda: self.lockins.read_x(n)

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

    def _cut(self, p, stage, z, abort):
        """One stage line cut at the current Z. Returns (positions_um, signal)."""
        st = self.state.settings
        self.controller.move_xy(p["x0"], p["y0"], abort)       # back to the cut start
        ox, oy = float(st.get("x_offset_um", 0.0)), float(st.get("y_offset_um", 0.0))
        read = self._reader(p["signal"])
        last = [0.0]
        # Safety cap on position polls (each takes ≳30 ms): 3× the expected cut time.
        n_polls = int(3 * abs(p["dist"]) / p["speed"] / 0.03) + 500

        def on_point(xs, rs):
            if time.time() - last[0] > 0.15:                   # keep the plot responsive
                last[0] = time.time()
                self.trace_sig.emit(stage, z, list(xs), list(rs))

        if p["axis"] == "X":
            target = x_um_to_raw(p["x0"] + p["sign"] * p["dist"] + ox)
            return self.esp.streamed_cut(1, target, p["speed"] / abs(X_SCALE), read,
                                         to_user=lambda raw: x_raw_to_um(raw) - ox,
                                         on_point=on_point, abort_flag=abort,
                                         max_points=n_polls)
        target = y_um_to_raw(p["y0"] + p["sign"] * p["dist"] + oy)
        return self.esp.streamed_cut(2, target, p["speed"] / abs(Y_SCALE), read,
                                     to_user=lambda raw: y_raw_to_um(raw) - oy,
                                     on_point=on_point, abort_flag=abort,
                                     max_points=n_polls)

    def _at_height(self, p, stage, z, abort):
        self.controller.set_z(z)
        if p["settle_s"]:
            time.sleep(p["settle_s"])
        xs, rs = self._cut(p, stage, z, abort)
        spot, fit = fit_edge(xs, rs)
        self.cut_sig.emit(stage, z, list(xs), list(rs), fit)
        self.height_sig.emit(stage, z, spot)
        self.heights.append((stage, z, spot))
        return spot

    @counts_as_scan
    def _run(self, p) -> tuple[bool, str, dict | None]:
        self._stop[0] = False
        abort = lambda: self._stop[0]
        self.heights = []
        self.started_sig.emit()
        self.controller.scan_signals.activate_tab.emit(TAB_NAME)
        self.controller.log(f"Find focus: {p['axis']} cut {p['dist']:g} µm from "
                            f"({p['x0']:g}, {p['y0']:g}), Z from {p['z_start']:g} mm")
        result = None
        try:
            best_z, best = p["z_start"], math.inf
            for i in range(p["n_rough"]):
                if abort():
                    raise InterruptedError
                z = p["z_start"] + i * p["rough_step"]
                self.status_sig.emit(f"Rough {i + 1}/{p['n_rough']}: Z = {z:.4f} mm")
                spot = self._at_height(p, "rough", z, abort)
                if spot is not None and spot < best:
                    best, best_z = spot, z
            if not math.isfinite(best):
                raise RuntimeError("No edge could be fitted at any rough height — "
                                   "check that the cut crosses an edge.")
            self.controller.set_z(p["z_start"])               # cancel backlash
            half = (p["n_fine"] - 1) // 2
            for i in range(p["n_fine"]):
                if abort():
                    raise InterruptedError
                z = best_z + (i - half) * p["fine_step"]
                self.status_sig.emit(f"Fine {i + 1}/{p['n_fine']}: Z = {z:.4f} mm")
                spot = self._at_height(p, "fine", z, abort)
                if spot is not None and spot < best:
                    best, best_z = spot, z
            if abort():
                raise InterruptedError
            self.controller.set_z(p["z_start"])
            self.controller.set_z(best_z)
            self.controller.move_xy(p["x0"], p["y0"], abort)
            self.state.settings["focus_z_mm"] = float(best_z)
            self.state.settings["focus_spot_um"] = float(best)
            result = {"best_z_mm": float(best_z), "spot_size_um": float(best),
                      "heights_measured": len(self.heights)}
            msg = f"Focus found: Z = {best_z:.4f} mm, spot size {best:.3f} µm."
            aborted = False
        except InterruptedError:
            aborted, msg = True, "Stopped by user."
        except ZLimitError as e:
            aborted, msg = True, str(e)
        except Exception as e:
            aborted, msg = True, f"Find focus failed: {e}"
        self.controller.save_state()
        self.controller.log(f"Find focus: {msg}")
        self.finished_sig.emit(aborted, msg)
        self.result = result
        return aborted, msg, result

    # ── Display (GUI thread) ─────────────────────────────────────────────────

    def _on_started(self):
        self.start_btn.setEnabled(False); self.stop_btn.setEnabled(True)
        self.result_lbl.setText("")
        self._draw_z()

    def _draw_cut(self, stage, z, xs, rs, fit):
        ax = self.ax_cut
        ax.cla()
        if len(xs):
            ax.plot(xs, rs, ".-", markersize=3, linewidth=1, label="measured")
        if fit is not None and len(xs):
            xf = np.linspace(min(xs), max(xs), 200)
            ax.plot(xf, _sigmoid(xf, fit["x0"], fit["w"], fit["a"], fit["b"]), "r--",
                    linewidth=1.8, label=f"fit, spot {fit['spot']:.3f} µm")
        if len(xs):
            ax.legend(fontsize=8)
        title = "Line cut" if not stage else f"{stage.capitalize()} cut at Z = {z:.4f} mm"
        ax.set_title(title, fontsize=9)
        ax.set_xlabel(f"{self.cut_dir.currentText()[1]} position (µm)", fontsize=8)
        ax.set_ylabel(self.signal.currentText() or "signal", fontsize=8)
        ax.grid(True, alpha=0.3); ax.tick_params(labelsize=7)

    def _on_trace(self, stage, z, xs, rs):
        self._draw_cut(stage, z, xs, rs, None)
        self.canvas.draw_idle()

    def _on_cut(self, stage, z, xs, rs, fit):
        self._draw_cut(stage, z, xs, rs, fit)
        self.canvas.draw_idle()

    def _draw_z(self):
        ax = self.ax_z
        ax.cla()
        for stage, style in (("rough", "bo-"), ("fine", "ro-")):
            pts = [(z, s) for st, z, s in self.heights if st == stage and s is not None]
            if pts:
                ax.plot(*zip(*sorted(pts)), style, markersize=5, label=stage)
        valid = [(z, s) for _, z, s in self.heights if s is not None]
        if valid:
            z, s = min(valid, key=lambda t: t[1])
            ax.plot([z], [s], "k*", markersize=15, label="best")
            ax.legend(fontsize=8)
        ax.set_title("Spot size (25–75 % edge width) vs Z", fontsize=9)
        ax.set_xlabel("Z (mm)", fontsize=8); ax.set_ylabel("spot size (µm)", fontsize=8)
        ax.grid(True, alpha=0.3); ax.tick_params(labelsize=7)

    def _on_height(self, stage, z, spot):
        self._draw_z()
        self.canvas.draw_idle()

    def _on_finished(self, aborted, msg):
        self.start_btn.setEnabled(True); self.stop_btn.setEnabled(False)
        self.status_lbl.setText("Stopped." if aborted else "Done.")
        self.result_lbl.setText(msg)
        self.result_lbl.setStyleSheet(f"font-weight:bold; color:{'#c0392b' if aborted else '#1e8449'};")
        self._draw_z(); self.canvas.draw_idle()
        if aborted and msg.startswith("Refused"):
            QMessageBox.warning(self, "Move refused", msg)

    # ── Saving ───────────────────────────────────────────────────────────────

    def _browse(self):
        path = QFileDialog.getExistingDirectory(self, "Choose folder", self.folder.text())
        if path:
            self.folder.setText(path)

    def save_data(self, filename: str | None = None) -> str:
        return self._gui.call(lambda: self._save_gui(filename))

    def _save_gui(self, filename=None) -> str:
        if not self.heights:
            raise RuntimeError("No focus data — run Find focus first.")
        if filename:
            self.filename.setText(filename.strip())
        folder = self.folder.text().strip()
        os.makedirs(folder, exist_ok=True)
        base = unique_name(folder, self.filename.text().strip() or "focus")
        self.filename.setText(base)
        path = os.path.join(folder, base + ".txt")
        res = self.result or {}
        lines = ["Find focus — white-light microscope (agentic control)",
                 f"Date/Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                 f"Cut: {self.cut_dir.currentText()} from ({self.x0.text()}, {self.y0.text()}) µm, "
                 f"{self.dist.text()} µm at {self.speed.text()} µm/s, signal {self.signal.currentText()}",
                 f"Best Z (mm): {res.get('best_z_mm')}   spot size (µm): {res.get('spot_size_um')}",
                 "", *instrument_state_lines(self.controller), "",
                 "Columns: stage(0=rough,1=fine) Z(mm) spot_size(um, nan = fit failed)"]
        rows = [[0 if s == "rough" else 1, z, math.nan if v is None else v] for s, z, v in self.heights]
        np.savetxt(path, np.asarray(rows, float), header=header_text(lines), comments="",
                   fmt="%.6g", encoding="utf-8")
        self.fig.savefig(os.path.join(folder, base + ".png"), dpi=150)
        self.controller.log(f"Focus data saved: {path}")
        return path

    def _save(self):
        try:
            path = self._save_gui()
        except Exception as e:
            QMessageBox.information(self, "Save", str(e))
            return
        QMessageBox.information(self, "Saved", f"Saved:\n{path}")

    # ── Agent API ────────────────────────────────────────────────────────────

    _FIELDS = {"start_x_um": "x0", "start_y_um": "y0", "cut_length_um": "dist",
               "cut_speed_um_s": "speed", "z_start_mm": "z_start", "rough_heights": "n_rough",
               "rough_step_mm": "rough_step", "fine_heights": "n_fine", "fine_step_mm": "fine_step",
               "settle_s": "settle_s", "folder": "folder", "filename": "filename"}

    def get_settings(self) -> dict:
        def _get():
            s = {k: getattr(self, f).text() for k, f in self._FIELDS.items()}
            s.update({"cut_direction": self.cut_dir.currentText()[:2],
                      "cut_direction_options": [d[:2] for d in CUT_DIRECTIONS],
                      "signal": self.signal.currentText(),
                      "signals_available": [self.signal.itemText(i) for i in range(self.signal.count())],
                      "z_max_mm": self.controller.z_max(), "running": self._busy(),
                      "last_result": self.result})
            return s
        return self._gui.call(_get)

    def apply_settings(self, s: dict) -> list[str]:
        def _apply():
            warnings = []
            if "cut_direction" in s:
                want = str(s["cut_direction"]).strip().upper().replace("−", "-")
                if want in ("X", "Y"):
                    want = "+" + want
                match = [i for i, d in enumerate(CUT_DIRECTIONS) if d[:2] == want[:2]]
                if match:
                    self.cut_dir.setCurrentIndex(match[0])
                else:
                    warnings.append(f"'{s['cut_direction']}' is not a cut direction. Options: "
                                    f"{[d[:2] for d in CUT_DIRECTIONS]}")
            for key, combo in (("signal", self.signal),):
                if key in s:
                    idx = combo.findText(str(s[key]))
                    if idx < 0:
                        warnings.append(f"'{s[key]}' is not valid for {key}. Options: "
                                        f"{[combo.itemText(i) for i in range(combo.count())]}")
                    else:
                        combo.setCurrentIndex(idx)
            for k, f in self._FIELDS.items():
                if k in s:
                    getattr(self, f).setText(str(s[k]))
            self.controller.scan_signals.activate_tab.emit(TAB_NAME)
            return warnings
        return self._gui.call(_apply)

    def run_find_focus_blocking(self) -> dict:
        if self._busy():
            return {"error": "Find focus is already running"}
        try:
            p = self._gui.call(self._collect)
        except Exception as e:
            return {"error": str(e)}
        self._thread = threading.current_thread()
        try:
            aborted, msg, result = self._run(p)
        finally:
            self._thread = None
        self._gui.call(lambda: None)
        if aborted:
            return {"error": msg}
        return {"message": msg, **result, "png_b64": self._gui.call(lambda: figure_png_b64(self.fig))}
