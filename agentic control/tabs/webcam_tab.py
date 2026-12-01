# tabs/webcam_tab.py
"""
Webcam — watch the sample camera while moving the spot.

  * camera (DirectShow, mirrored and rotated like the old arduino program),
    with an optional centre crosshair
  * sample stage X / Y (ESP301, µm — this microscope has no galvo; the stage
    is what moves the spot) and the Z stage (MLJ050, mm): jog buttons with a
    choice of step, absolute Go boxes, and keyboard jogging
  * the Arduino hardware: shutter, pellicle, beam splitter, LED and the two
    beam-steering motors

Keyboard (click the camera first): arrow keys jog X/Y, Page Up / Page Down
jog Z; hold Shift for 10× steps. Clicks pile up: five quick clicks move five
steps, the stage just goes straight to the final position.

The whole tab uses a dark theme.
"""
from __future__ import annotations

import base64
import threading

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QDoubleValidator, QImage, QIntValidator, QPixmap
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox, QPushButton,
    QLineEdit, QLabel, QSlider, QMessageBox, QComboBox, QCheckBox, QScrollArea, QFrame,
)

from helpers.scan_common import compact_controls

TAB_NAME = "Webcam"
CAMERA_INDEX = 0
XY_STEPS_UM = ["0.1", "0.5", "1", "2", "5", "10", "50"]
Z_STEPS_MM = ["0.0005", "0.001", "0.005", "0.01", "0.05", "0.1", "0.5"]
Z_LIMITS_MM = (0.0, 48.0)          # MLJ050 travel used by the driver

ACTIONS = {
    "open_shutter": "Open shutter", "close_shutter": "Close shutter",
    "insert_pellicle": "Insert pellicle", "remove_pellicle": "Remove pellicle",
    "insert_bs": "Insert beam splitter", "remove_bs": "Remove beam splitter",
    "release_a": "Release motor A", "release_b": "Release motor B",
}

DARK = """
QWidget#webcamTab, QWidget#webcamTab QWidget { background:#1e1f22; color:#dcdcdc; }
QWidget#webcamTab QGroupBox { border:1px solid #3c3f44; border-radius:4px; margin-top:10px; padding-top:6px; }
QWidget#webcamTab QGroupBox::title { subcontrol-origin:margin; left:8px; padding:0 4px; color:#8ab4f8; }
QWidget#webcamTab QPushButton { background:#2d3036; border:1px solid #4a4e55; border-radius:3px; padding:4px 8px; }
QWidget#webcamTab QPushButton:hover { background:#383c43; }
QWidget#webcamTab QPushButton:pressed { background:#4a4f58; }
QWidget#webcamTab QPushButton:disabled { color:#6b6e73; }
QWidget#webcamTab QPushButton#jog { font-size:15px; font-weight:bold; min-width:38px; min-height:30px; }
QWidget#webcamTab QLineEdit, QWidget#webcamTab QComboBox { background:#2b2d31; border:1px solid #4a4e55;
    border-radius:3px; padding:2px 4px; selection-background-color:#3d5a80; }
QWidget#webcamTab QComboBox QAbstractItemView { background:#2b2d31; color:#dcdcdc; selection-background-color:#3d5a80; }
QWidget#webcamTab QCheckBox::indicator { width:13px; height:13px; border:1px solid #6b6e73; background:#2b2d31; }
QWidget#webcamTab QCheckBox::indicator:checked { background:#8ab4f8; }
QWidget#webcamTab QSlider::groove:horizontal { height:4px; background:#4a4e55; }
QWidget#webcamTab QSlider::handle:horizontal { background:#8ab4f8; width:12px; margin:-5px 0; border-radius:6px; }
QWidget#webcamTab QLabel#camera { background:#000; border:1px solid #3c3f44; color:#6b6e73; }
QWidget#webcamTab QLabel#readout { font-family:Consolas; font-size:12px; color:#a8e6a3; }
QWidget#webcamTab QLabel#status { color:#c8c8c8; }
QWidget#webcamTab QScrollArea { border:none; }
"""


def _open_camera():
    """DirectShow, like the new microscope: the Windows default backend takes 10-15 s."""
    import cv2
    return cv2.VideoCapture(CAMERA_INDEX, cv2.CAP_DSHOW)


def _prepare_frame(frame, crosshair: bool = False):
    """Mirror, rotate 90° CCW, convert BGR→RGB (as the old program did)."""
    import cv2
    frame = cv2.flip(frame, 1)
    frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    if crosshair:
        h, w = rgb.shape[:2]
        cv2.line(rgb, (w // 2, 0), (w // 2, h), (255, 60, 60), 1)
        cv2.line(rgb, (0, h // 2), (w, h // 2), (255, 60, 60), 1)
    return rgb


class _StageMover:
    """Moves X, Y, Z in one background thread, always to the latest target.

    Jogs add to the *target*, so quick repeated clicks accumulate instead of
    queueing a slow move per click.
    """

    def __init__(self, tab):
        self.tab = tab
        self._cv = threading.Condition()
        self._pending: dict[str, float] = {}
        self.target: dict[str, float] = {}
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def current(self, axis: str) -> float:
        with self._cv:
            if axis in self.target:
                return self.target[axis]
        return self.tab.position(axis)

    def go(self, axis: str, value: float):
        with self._cv:
            self.target[axis] = value
            self._pending[axis] = value
            self._cv.notify()

    def busy(self) -> bool:
        with self._cv:
            return bool(self._pending) or self.tab._moving

    def _loop(self):
        while True:
            with self._cv:
                while not self._pending and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return
                axis, value = next(iter(self._pending.items()))
                del self._pending[axis]
            self.tab._do_move(axis, value)
            with self._cv:
                if axis not in self._pending:      # reached the latest target
                    self.target.pop(axis, None)

    def shutdown(self):
        with self._cv:
            self._stop = True
            self._cv.notify()


class WebcamTab(QWidget):
    status_sig = pyqtSignal(str)
    moved_sig = pyqtSignal()

    def __init__(self, controller):
        super().__init__()
        self.setObjectName("webcamTab")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(DARK)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self.controller = controller
        self.state = controller.state
        self.ard = controller.get_instrument("Arduino")
        self.has_xy = controller.get_instrument("ESP") is not None
        self.has_z = controller.get_instrument("ZStage") is not None
        self._cap = None
        self._cam_lock = threading.Lock()
        self._last_rgb = None
        self._moving = False
        self.mover = _StageMover(self)
        st = self.state.settings

        dv = QDoubleValidator(-1e9, 1e9, 6, self)

        # ── Camera (left) ────────────────────────────────────────────────────
        self.cam_lbl = QLabel("Camera off — press “Camera on”")
        self.cam_lbl.setObjectName("camera")
        self.cam_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cam_lbl.setMinimumSize(480, 480)
        self.cam_lbl.mousePressEvent = lambda e: self.setFocus()
        self.cam_btn = QPushButton("Camera on")
        self.cam_btn.clicked.connect(self.toggle_camera)
        self.cross_chk = QCheckBox("Centre crosshair")
        self.cross_chk.setChecked(bool(st.get("webcam_crosshair", True)))
        self.cross_chk.stateChanged.connect(lambda v: st.__setitem__("webcam_crosshair", bool(v)))
        cam_row = QHBoxLayout()
        cam_row.addWidget(self.cam_btn); cam_row.addWidget(self.cross_chk); cam_row.addStretch(1)
        cam_row.addWidget(QLabel("Keys: arrows = X/Y, PgUp/PgDn = Z, Shift = 10×"))
        left = QVBoxLayout()
        left.addWidget(self.cam_lbl, 1)
        left.addLayout(cam_row)

        # ── Stage X / Y ──────────────────────────────────────────────────────
        xy_box = QGroupBox("Sample stage X / Y (µm)")
        xg = QGridLayout(xy_box)
        self.xy_step = QComboBox(); self.xy_step.addItems(XY_STEPS_UM); self.xy_step.setEditable(True)
        self.xy_step.setCurrentText(str(st.get("webcam_xy_step_um", "1")))
        self.xy_step.currentTextChanged.connect(lambda t: st.__setitem__("webcam_xy_step_um", t))
        pad = QGridLayout()
        for label, (r, c), (axis, sign) in (("↑", (0, 1), ("y", +1)), ("←", (1, 0), ("x", -1)),
                                            ("→", (1, 2), ("x", +1)), ("↓", (2, 1), ("y", -1))):
            b = QPushButton(label); b.setObjectName("jog")
            b.setEnabled(self.has_xy)
            b.clicked.connect(lambda _, a=axis, s=sign: self._jog_clicked(a, s))
            pad.addWidget(b, r, c)
        self.inv_x = QCheckBox("invert ←→"); self.inv_y = QCheckBox("invert ↑↓")
        self.inv_x.setChecked(bool(st.get("webcam_invert_x", False)))
        self.inv_y.setChecked(bool(st.get("webcam_invert_y", False)))
        self.inv_x.stateChanged.connect(lambda v: st.__setitem__("webcam_invert_x", bool(v)))
        self.inv_y.stateChanged.connect(lambda v: st.__setitem__("webcam_invert_y", bool(v)))
        for chk in (self.inv_x, self.inv_y):
            chk.setToolTip("Flip the direction so the spot moves the way the arrow points on the camera image.")
        pad.addWidget(self.inv_x, 3, 0, 1, 2); pad.addWidget(self.inv_y, 3, 2, 1, 2)
        self.x_go = QLineEdit(); self.x_go.setValidator(dv)
        self.y_go = QLineEdit(); self.y_go.setValidator(dv)
        go_xy = QPushButton("Go"); go_xy.setEnabled(self.has_xy)
        go_xy.clicked.connect(self._go_xy)
        for w in (self.x_go, self.y_go):
            w.returnPressed.connect(self._go_xy)
        xg.addLayout(pad, 0, 0, 3, 1)
        xg.addWidget(QLabel("Step (µm):"), 0, 1); xg.addWidget(self.xy_step, 0, 2)
        xg.addWidget(QLabel("X:"), 1, 1); xg.addWidget(self.x_go, 1, 2)
        xg.addWidget(QLabel("Y:"), 2, 1); xg.addWidget(self.y_go, 2, 2)
        xg.addWidget(go_xy, 3, 2)
        if not self.has_xy:
            xy_box.setToolTip("ESP301 not connected")

        # ── Z stage ──────────────────────────────────────────────────────────
        z_box = QGroupBox("Z stage (mm)")
        zg = QGridLayout(z_box)
        self.z_step = QComboBox(); self.z_step.addItems(Z_STEPS_MM); self.z_step.setEditable(True)
        self.z_step.setCurrentText(str(st.get("webcam_z_step_mm", "0.005")))
        self.z_step.currentTextChanged.connect(lambda t: st.__setitem__("webcam_z_step_mm", t))
        z_up = QPushButton("Z +"); z_dn = QPushButton("Z −")
        for b, s in ((z_up, +1), (z_dn, -1)):
            b.setObjectName("jog"); b.setEnabled(self.has_z)
            b.clicked.connect(lambda _, s=s: self._jog_clicked("z", s))
        self.z_go = QLineEdit(); self.z_go.setValidator(dv)
        self.z_go.returnPressed.connect(self._go_z)
        go_z = QPushButton("Go"); go_z.setEnabled(self.has_z); go_z.clicked.connect(self._go_z)
        zg.addWidget(z_up, 0, 0); zg.addWidget(z_dn, 1, 0)
        zg.addWidget(QLabel("Step (mm):"), 0, 1); zg.addWidget(self.z_step, 0, 2)
        zg.addWidget(QLabel("Z:"), 1, 1); zg.addWidget(self.z_go, 1, 2); zg.addWidget(go_z, 1, 3)
        if not self.has_z:
            z_box.setToolTip("Z stage not connected")

        self.pos_lbl = QLabel(); self.pos_lbl.setObjectName("readout")

        # ── Arduino: beam path, LED, steering motors ─────────────────────────
        beam = QGroupBox("Beam path")
        bg = QGridLayout(beam)
        for row, pair in enumerate((("open_shutter", "close_shutter"),
                                    ("insert_pellicle", "remove_pellicle"),
                                    ("insert_bs", "remove_bs"))):
            for col, action in enumerate(pair):
                b = QPushButton(ACTIONS[action]); b.setEnabled(self.ard is not None)
                b.clicked.connect(lambda _, a=action: self._async(self.run_action, a))
                bg.addWidget(b, row, col)

        led = QGroupBox("LED brightness")
        lh = QHBoxLayout(led)
        self.led = QSlider(Qt.Orientation.Horizontal); self.led.setRange(0, 255)
        self.led.setValue(int(st.get("led_brightness") or 0))
        self.led_val = QLabel(str(self.led.value())); self.led_val.setFixedWidth(28)
        self.led.valueChanged.connect(lambda v: self.led_val.setText(str(v)))
        set_led = QPushButton("Set"); set_led.setEnabled(self.ard is not None)
        set_led.clicked.connect(lambda: self._async(self.set_led, self.led.value()))
        lh.addWidget(self.led, 1); lh.addWidget(self.led_val); lh.addWidget(set_led)

        mot = QGroupBox("Beam-steering motors (steps)")
        mg = QGridLayout(mot)
        iv = QIntValidator(-10_000_000, 10_000_000, self)
        self.steps = {}
        for row, (m, label) in enumerate((("B", "Horizontal (B):"), ("A", "Vertical (A):"))):
            self.steps[m] = QLineEdit("0"); self.steps[m].setValidator(iv)
            send = QPushButton("Move"); send.setEnabled(self.ard is not None)
            send.clicked.connect(lambda _, m=m: self._async(self.move_motor, m, self.steps[m].text()))
            rel = QPushButton("Release"); rel.setEnabled(self.ard is not None)
            rel.clicked.connect(lambda _, a=f"release_{m.lower()}": self._async(self.run_action, a))
            mg.addWidget(QLabel(label), row, 0); mg.addWidget(self.steps[m], row, 1)
            mg.addWidget(send, row, 2); mg.addWidget(rel, row, 3)

        self.state_lbl = QLabel(); self.state_lbl.setObjectName("readout")
        self.status_lbl = QLabel(); self.status_lbl.setObjectName("status")
        self.status_lbl.setWordWrap(True)
        missing = [n for n, ok in (("ESP301", self.has_xy), ("Z stage", self.has_z),
                                   ("Arduino", self.ard is not None)) if not ok]
        self.status_lbl.setText("Not connected: " + ", ".join(missing) if missing else "Ready.")

        right_w = QWidget(); right = QVBoxLayout(right_w)
        for w in (xy_box, z_box, self.pos_lbl, beam, led, mot, self.state_lbl, self.status_lbl):
            right.addWidget(w)
        right.addStretch(1)
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(right_w)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        compact_controls(scroll, right_w, max_width=430)

        outer = QHBoxLayout(self)
        outer.addLayout(left, 1)
        outer.addWidget(scroll, 0)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update_frame)
        self.status_sig.connect(self._on_status, Qt.ConnectionType.QueuedConnection)
        self.moved_sig.connect(self._refresh, Qt.ConnectionType.QueuedConnection)
        controller.scan_signals.control_set.connect(lambda *_: self._refresh(),
                                                    Qt.ConnectionType.QueuedConnection)
        self._refresh()

    # ── Stage ────────────────────────────────────────────────────────────────

    def position(self, axis: str) -> float:
        key = {"x": "x_pos_um", "y": "y_pos_um", "z": "z_pos_mm"}[axis]
        return float(self.state.settings.get(key) or 0.0)

    def _step(self, axis: str) -> float:
        combo = self.z_step if axis == "z" else self.xy_step
        try:
            return abs(float(combo.currentText()))
        except ValueError:
            return 0.0

    def _sign(self, axis: str, sign: int) -> int:
        inv = {"x": self.inv_x, "y": self.inv_y}.get(axis)
        return -sign if inv is not None and inv.isChecked() else sign

    def _target_for_jog(self, axis: str, sign: int, count: int = 1, step: float | None = None) -> float:
        step = self._step(axis) if step is None else abs(float(step))
        target = self.mover.current(axis) + self._sign(axis, sign) * step * count
        if axis == "z":
            target = min(max(target, Z_LIMITS_MM[0]), Z_LIMITS_MM[1])
        return target

    def _available(self, axis: str) -> bool:
        return self.has_z if axis == "z" else self.has_xy

    def _jog_clicked(self, axis: str, sign: int, count: int = 1):
        if not self._available(axis):
            return
        self.mover.go(axis, self._target_for_jog(axis, sign, count))
        self._refresh()

    def _go_xy(self):
        for axis, w in (("x", self.x_go), ("y", self.y_go)):
            if w.text().strip():
                try:
                    self.mover.go(axis, float(w.text()))
                except ValueError:
                    pass
        self._refresh()

    def _go_z(self):
        try:
            z = float(self.z_go.text())
        except ValueError:
            return
        if not Z_LIMITS_MM[0] <= z <= Z_LIMITS_MM[1]:
            self.status_lbl.setText(f"Z must be within {Z_LIMITS_MM[0]}–{Z_LIMITS_MM[1]} mm.")
            return
        self.mover.go("z", z)
        self._refresh()

    def _do_move(self, axis: str, value: float):
        """Runs in the mover thread."""
        self._moving = True
        self.moved_sig.emit()
        try:
            if axis == "x":
                self.controller.move_x(value)
            elif axis == "y":
                self.controller.move_y(value)
            else:
                self.controller.set_z(value)
        except Exception as e:
            self.status_sig.emit(f"{axis.upper()} move failed: {e}")
        finally:
            self._moving = False
            self.moved_sig.emit()

    def keyPressEvent(self, event):
        k = event.key()
        mult = 10 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
        keys = {Qt.Key.Key_Left: ("x", -1), Qt.Key.Key_Right: ("x", +1),
                Qt.Key.Key_Up: ("y", +1), Qt.Key.Key_Down: ("y", -1),
                Qt.Key.Key_PageUp: ("z", +1), Qt.Key.Key_PageDown: ("z", -1)}
        if k in keys:
            self._jog_clicked(*keys[k], count=mult)
            event.accept()
        else:
            super().keyPressEvent(event)

    def _refresh(self):
        def fmt(axis, unit):
            if not self._available(axis):
                return "n/c"
            v = self.position(axis)
            t = self.mover.target.get(axis)
            return f"{v:.4f} {unit}" + (f" → {t:.4f}" if t is not None else "")
        busy = " (moving…)" if self.mover.busy() else ""
        self.pos_lbl.setText(f"X {fmt('x', 'µm')}\nY {fmt('y', 'µm')}\nZ {fmt('z', 'mm')}{busy}")
        st = self.state.settings
        f = lambda v: "unknown" if v is None else str(v)
        self.state_lbl.setText(
            f"Shutter open      : {f(st.get('arduino_shutter_open'))}\n"
            f"Pellicle inserted : {f(st.get('pellicle_inserted'))}\n"
            f"Beam splitter in  : {f(st.get('beamsplitter_inserted'))}\n"
            f"LED brightness    : {f(st.get('led_brightness'))}\n"
            f"Motor A / B steps : {st.get('motor_a_net_steps', 0)} / {st.get('motor_b_net_steps', 0)}")

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh()

    # ── Arduino actions (any thread) ─────────────────────────────────────────

    def _require(self):
        if self.ard is None:
            raise RuntimeError("Arduino is not connected")

    def run_action(self, action: str) -> dict:
        self._require()
        reply = self.ard.command(action)
        self.controller.log(f"Arduino: {ACTIONS.get(action, action)} (reply: {reply!r})")
        self.controller.save_state()
        self.status_sig.emit(f"{ACTIONS.get(action, action)} — reply: {reply or '(none)'}")
        return {"status": "ok", "action": action, "reply": reply}

    def move_motor(self, motor: str, steps) -> dict:
        self._require()
        reply = self.ard.move_motor(motor, int(steps))
        self.controller.log(f"Arduino: motor {motor} {int(steps)} steps (reply: {reply!r})")
        self.controller.save_state()
        self.status_sig.emit(f"Motor {motor}: {int(steps)} steps — reply: {reply or '(none)'}")
        return {"status": "ok", "motor": motor, "steps": int(steps), "reply": reply}

    def set_led(self, brightness) -> dict:
        self._require()
        reply = self.ard.set_led(int(brightness))
        self.controller.save_state()
        self.status_sig.emit(f"LED set to {int(brightness)}")
        return {"status": "ok", "led_brightness": int(brightness), "reply": reply}

    def _async(self, fn, *args):
        def run():
            try:
                fn(*args)
            except Exception as e:
                self.status_sig.emit(f"Error: {e}")
        threading.Thread(target=run, daemon=True).start()

    def _on_status(self, msg):
        self.status_lbl.setText(msg)
        self._refresh()

    # ── Camera ───────────────────────────────────────────────────────────────

    def camera_on(self) -> bool:
        return self._timer.isActive()

    def toggle_camera(self):
        if self._timer.isActive():
            self._timer.stop()
            with self._cam_lock:
                if self._cap is not None:
                    self._cap.release()
                    self._cap = None
            self.cam_lbl.clear(); self.cam_lbl.setText("Camera off — press “Camera on”")
            self.cam_btn.setText("Camera on")
            return
        with self._cam_lock:
            self._cap = _open_camera()
            ok = self._cap.isOpened()
        if not ok:
            QMessageBox.warning(self, "Camera", "Could not open the camera.")
            return
        self._timer.start(30)
        self.cam_btn.setText("Camera off")
        self.setFocus()

    def _update_frame(self):
        with self._cam_lock:
            if self._cap is None:
                return
            ok, frame = self._cap.read()
        if not ok:
            return
        self._last_rgb = _prepare_frame(frame)
        rgb = _prepare_frame(frame, self.cross_chk.isChecked())
        h, w, _ = rgb.shape
        img = QImage(rgb.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()
        self.cam_lbl.setPixmap(QPixmap.fromImage(img).scaled(
            self.cam_lbl.size(), Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.FastTransformation))

    def capture_frame_b64(self) -> str | None:
        """One frame as base64 PNG (opens the camera briefly if it is off)."""
        import cv2
        rgb = None
        if self._timer.isActive() and self._last_rgb is not None:
            rgb = self._last_rgb
        else:
            with self._cam_lock:
                cap = _open_camera()
                ok = False
                try:
                    for _ in range(5):          # first frames are often dark
                        ok, frame = cap.read()
                finally:
                    cap.release()
            if ok:
                rgb = _prepare_frame(frame)
        if rgb is None:
            return None
        ok, buf = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
        return base64.standard_b64encode(buf.tobytes()).decode() if ok else None

    # ── Agent API ────────────────────────────────────────────────────────────

    def jog(self, axis: str, direction: str, count: int = 1, step: float | None = None) -> dict:
        """Jog X/Y (µm) or Z (mm) and wait until the stage is there."""
        axis = str(axis).lower()
        if axis not in ("x", "y", "z"):
            return {"error": "axis must be x, y or z"}
        if not self._available(axis):
            return {"error": f"{'Z stage' if axis == 'z' else 'ESP301'} is not connected"}
        sign = -1 if str(direction).strip().startswith("-") else 1
        count = max(1, int(count))
        target = self._target_for_jog(axis, sign, count, step)
        self.mover.go(axis, target)
        while self.mover.busy():
            threading.Event().wait(0.05)
        self.moved_sig.emit()
        unit = "mm" if axis == "z" else "µm"
        return {"status": "ok", "axis": axis, "position": self.position(axis), "unit": unit}

    def get_settings(self) -> dict:
        st = self.state.settings
        return {
            "camera_on": self.camera_on(), "crosshair": self.cross_chk.isChecked(),
            "x_um": self.position("x") if self.has_xy else None,
            "y_um": self.position("y") if self.has_xy else None,
            "z_mm": self.position("z") if self.has_z else None,
            "xy_step_um": self.xy_step.currentText(), "z_step_mm": self.z_step.currentText(),
            "invert_x": self.inv_x.isChecked(), "invert_y": self.inv_y.isChecked(),
            "stage_xy_connected": self.has_xy, "z_stage_connected": self.has_z,
            "arduino_connected": self.ard is not None,
            "actions_available": list(ACTIONS),
            "shutter_open": st.get("arduino_shutter_open"),
            "pellicle_inserted": st.get("pellicle_inserted"),
            "beamsplitter_inserted": st.get("beamsplitter_inserted"),
            "led_brightness": st.get("led_brightness"),
            "motor_a_net_steps": st.get("motor_a_net_steps"),
            "motor_b_net_steps": st.get("motor_b_net_steps"),
            "note": "Arduino states are what this program last commanded; the Arduino does not report them back.",
        }

    def closeEvent(self, event):
        self._timer.stop()
        self.mover.shutdown()
        with self._cam_lock:
            if self._cap is not None:
                self._cap.release()
        event.accept()
