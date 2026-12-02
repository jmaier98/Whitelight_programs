"""Small pieces shared by the 2D, 3D and 4D scan tabs."""
from __future__ import annotations

import base64
import io
import os
import re
import threading
import warnings
from contextlib import contextmanager

import numpy as np
from PyQt6.QtCore import QObject, QThread, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import QComboBox

GATE_CUT = "Gate line cut (TG, BG)"


def parse_list(text: str) -> np.ndarray:
    """'1, 0.5, 0' → array([1., 0.5, 0.])"""
    vals = [v for v in text.replace(";", ",").split(",") if v.strip()]
    return np.asarray([float(v) for v in vals], float)


def axis_values(start: float, end: float, step: float) -> np.ndarray:
    """start → end in |step| increments (end included when it lands on a step)."""
    step = abs(float(step))
    if step == 0:
        raise ValueError("step must be > 0")
    if start == end:
        return np.asarray([float(start)], float)
    n = int(np.floor(abs(end - start) / step + 1e-9)) + 1
    return float(start) + np.sign(end - start) * step * np.arange(n)


def interleave_order(n: int) -> list[int]:
    """Every other index out, the skipped ones back: 7 points → 0,2,4,6,5,3,1."""
    return list(range(0, n, 2)) + list(range(1, n, 2))[::-1]


def second_values(axis: str, vals, bg_start: float, bg_end: float) -> list:
    """Back-gate value for every point of a 'Gate line cut' axis (None otherwise)."""
    if axis != GATE_CUT:
        return [None] * len(vals)
    return list(np.linspace(float(bg_start), float(bg_end), len(vals)))


@contextmanager
def quiet():
    """Silence numpy's 'mean of empty slice' warnings for unfilled pixels."""
    with warnings.catch_warnings(), np.errstate(all="ignore"):
        warnings.simplefilter("ignore", category=RuntimeWarning)
        yield


def auto_clim(img: np.ndarray) -> tuple[float, float]:
    vals = img[np.isfinite(img)]
    if vals.size == 0:
        return 0.0, 1.0
    lo, hi = float(vals.min()), float(vals.max())
    return (lo - 0.5, hi + 0.5) if lo == hi else (lo, hi)


def pixel_extent(xs, ys) -> list[float]:
    """imshow extent with each value at the centre of its pixel."""
    def edges(v):
        v = np.asarray(v, float)
        if len(v) == 1:
            return v[0] - 0.5, v[0] + 0.5
        d = (v[1] - v[0]) / 2
        return v[0] - d, v[-1] + d
    x0, x1 = edges(xs)
    y0, y1 = edges(ys)
    return [x0, x1, y0, y1]


def compact_controls(scroll, content, max_width: int = 500):
    """Keep a tab's settings column narrow so the plots get the space.

    Long axis names would otherwise make every drop-down (and so the whole
    column) as wide as its longest entry; the full text still shows when the
    list is opened.
    """
    for combo in content.findChildren(QComboBox):
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(12)
    scroll.setMinimumWidth(min(content.sizeHint().width() + 20, max_width))
    scroll.setMaximumWidth(max_width + 60)
    # If the contents still do not fit, scroll sideways rather than cut them off.
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)


def channel_index(combo: QComboBox, want) -> int:
    """Accept 'data3', '3', or the full item text."""
    w = str(want).strip().lower()
    if w.isdigit():
        w = f"data{w}"
    for i in range(combo.count()):
        t = combo.itemText(i).lower()
        if t == w or t.split(":")[0] == w:
            return i
    return -1


def unique_name(folder: str, base: str) -> str:
    """base, or the next free base_1, base_2 … so no existing file is overwritten.

    The tabs put the saved name back in the filename box, so the next save
    arrives here as e.g. 'scan_1'. Its number is treated as a counter, not
    as part of the name: 'scan_1' (taken) gives 'scan_2', not 'scan_1_1'.
    Only short counters (1-3 digits) are treated this way, so a name like
    'run_20251203' becomes 'run_20251203_1'.
    """
    used = {os.path.splitext(f)[0] for f in os.listdir(folder)} if os.path.isdir(folder) else set()
    if base not in used:
        return base
    m = re.fullmatch(r"(.+)_(\d{1,3})", base)
    root = m.group(1) if m else base
    pat = re.compile(re.escape(root) + r"_(\d+)")
    n = max([int(mm.group(1)) for u in used if (mm := pat.fullmatch(u))] + [0]) + 1
    return f"{root}_{n}"


def figure_png_b64(fig, dpi: int = 70) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi)
    return base64.standard_b64encode(buf.getvalue()).decode()


def header_text(lines: list[str]) -> str:
    """Every header line starts with '#', so np.loadtxt(comments='#') skips it."""
    return "\n".join("# " + l if l else "#" for l in lines)


class GuiCaller(QObject):
    """Run a function on the GUI thread on behalf of a worker/agent thread.

    Widgets and the matplotlib figure must only be touched from the GUI thread;
    call() blocks the caller until the function has run there.
    """
    _sig = pyqtSignal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self._sig.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def call(self, fn, timeout: float = 120.0):
        if QThread.currentThread() is self.thread():
            return fn()
        req = {"fn": fn, "done": threading.Event()}
        self._sig.emit(req)
        if not req["done"].wait(timeout):
            raise RuntimeError("Timed out waiting for the GUI thread.")
        if "error" in req:
            raise RuntimeError(req["error"])
        return req.get("result")

    @pyqtSlot(object)
    def _run(self, req):
        try:
            req["result"] = req["fn"]()
        except Exception as e:
            req["error"] = str(e)
        finally:
            req["done"].set()
