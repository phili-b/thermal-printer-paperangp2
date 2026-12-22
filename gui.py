"""Paperang P2 Studio — Pure-Python PySide6 desktop GUI for thermal printing."""

from __future__ import annotations

import asyncio
import sys
import traceback
from dataclasses import replace
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageQt
from PySide6.QtCore import QPoint, QRect, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QShortcut,
)
from PySide6.QtMultimedia import (
    QCamera,
    QMediaCaptureSession,
    QMediaDevices,
    QVideoFrame,
    QVideoSink,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from algorithms import (
    WIDTH_PX,
    ProcessParams,
    _load_font,
    build_calibration_bands,
    bw_to_raster,
    halftone,
    preprocess_image,
    render_text_bw,
    simulate_thermal_print,
)
from printer import PaperangP2, PrinterInfo

ALGORITHMS = [
    ("dot_gain_ed", "Dot-Gain-Aware ED (Thermal PSF)"),
    ("atkinson", "Atkinson (Crisp Highlights)"),
    ("floyd", "Floyd-Steinberg (Serpentine)"),
    ("jjn", "Jarvis-Judice-Ninke (Smooth)"),
    ("stucki", "Stucki (Balanced)"),
    ("blue_noise", "Blue Noise (64×64 Void-Cluster)"),
    ("bayer8", "Ordered Bayer 8×8"),
    ("threshold", "Hard Threshold (Line Art)"),
]

PRESETS: dict[str, ProcessParams] = {
    "Portrait (Thermal Optimal)": ProcessParams(
        algorithm="dot_gain_ed",
        brightness=1.0,
        contrast=1.12,
        gamma=1.24,
        sharpness=1.35,
        clahe=0.25,
        auto_levels=True,
        hysteresis_comp=0.24,
        dot_gain=0.22,
    ),
    "Portrait (Atkinson Classic)": ProcessParams(
        algorithm="atkinson",
        brightness=1.0,
        contrast=1.10,
        gamma=1.22,
        sharpness=1.35,
        clahe=0.18,
        auto_levels=True,
        hysteresis_comp=0.15,
        dot_gain=0.20,
    ),
    "High-Detail Blue Noise": ProcessParams(
        algorithm="blue_noise",
        brightness=1.02,
        contrast=1.18,
        gamma=1.28,
        sharpness=1.50,
        clahe=0.30,
        auto_levels=True,
        hysteresis_comp=0.22,
        dot_gain=0.22,
    ),
    "Crisp Line Art / Diagram": ProcessParams(
        algorithm="threshold",
        brightness=1.0,
        contrast=1.35,
        gamma=1.0,
        sharpness=1.80,
        clahe=0.0,
        auto_levels=True,
        hysteresis_comp=0.0,
        dot_gain=0.15,
    ),
}

DARK_QSS = """
QMainWindow, QWidget {
    background-color: #14161a;
    color: #e6e8ec;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QGroupBox {
    border: 1px solid #2a2e38;
    border-radius: 8px;
    margin-top: 10px;
    padding: 10px 8px 8px 8px;
    font-weight: 600;
    color: #b7c0d0;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
}
QPushButton {
    background-color: #232732;
    border: 1px solid #353b4a;
    border-radius: 6px;
    padding: 6px 12px;
    color: #e6e8ec;
}
QPushButton:hover { background-color: #2e3442; border-color: #4b5468; }
QPushButton:pressed { background-color: #1c2029; }
QPushButton:checked {
    background-color: #2f5cf2;
    border-color: #4d74ff;
    color: #ffffff;
}
QPushButton#PrintBtn {
    background-color: #2563eb;
    border: 1px solid #3b82f6;
    color: #ffffff;
    font-weight: 700;
    font-size: 14px;
    padding: 10px 16px;
    border-radius: 8px;
}
QPushButton#PrintBtn:hover { background-color: #1d4ed8; }
QPushButton#PrintBtn:disabled { background-color: #2a3142; color: #7a8499; border-color: #353b4a; }
QComboBox, QSpinBox, QLineEdit, QPlainTextEdit {
    background-color: #1c1f26;
    border: 1px solid #323746;
    border-radius: 6px;
    padding: 5px 8px;
    color: #e6e8ec;
}
QTabWidget::pane {
    border: 1px solid #2a2e38;
    border-radius: 8px;
    background-color: #181b21;
}
QTabBar::tab {
    background-color: #1e222b;
    border: 1px solid #2a2e38;
    padding: 7px 14px;
    margin-right: 4px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    color: #9ba5b8;
}
QTabBar::tab:selected {
    background-color: #262b38;
    color: #ffffff;
    font-weight: 600;
}
QSlider::groove:horizontal {
    height: 5px;
    background: #2c313f;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background: #4f82ff;
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 7px;
}
QStatusBar {
    background-color: #101216;
    border-top: 1px solid #252934;
    color: #9ba5b8;
}
"""


def numpy_to_qpixmap(arr: np.ndarray) -> QPixmap:
    """Convert uint8 grayscale (H,W) or RGB (H,W,3) array to QPixmap safely."""
    arr = np.ascontiguousarray(arr)
    if arr.ndim == 2:
        h, w = arr.shape
        qimg = QImage(arr.data, w, h, w, QImage.Format.Format_Grayscale8).copy()
    else:
        h, w, _ = arr.shape
        qimg = QImage(arr.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


# ---------------------------------------------------------------------------
# Background workers (Processing + Printer Async I/O)
# ---------------------------------------------------------------------------


class RenderWorker(QThread):
    # Must not be named `finished`: that would shadow QThread.finished.
    rendered = Signal(object, object, object, int)  # orig_gray, bw, sim_rgb, req_id
    failed = Signal(str)

    def __init__(self, img: Image.Image, params: ProcessParams, density: int, req_id: int) -> None:
        super().__init__()
        self._img = img
        self._params = params
        self._density = density
        self._req_id = req_id

    def run(self) -> None:
        try:
            pre = preprocess_image(self._img, self._params)
            bw = halftone(pre, self._params)
            sim = simulate_thermal_print(bw, dot_gain=self._params.dot_gain, density=self._density)
            orig_u8 = (pre * 255.0).clip(0, 255).astype(np.uint8)
            self.rendered.emit(orig_u8, bw, sim, self._req_id)
        except Exception as e:
            self.failed.emit(f"{e}\n{traceback.format_exc()}")


class PrinterWorker(QThread):
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, coro_fn) -> None:
        super().__init__()
        self._coro_fn = coro_fn

    def run(self) -> None:
        try:
            res = asyncio.run(self._coro_fn())
            self.done.emit(res)
        except Exception as e:
            self.failed.emit(str(e))


# ---------------------------------------------------------------------------
# Interactive Preview Canvas (Zoom, Split Compare, Drag & Drop)
# ---------------------------------------------------------------------------


class PreviewCanvas(QWidget):
    file_dropped = Signal(Path)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setMinimumSize(420, 480)
        self._orig: QPixmap | None = None
        self._bw: QPixmap | None = None
        self._sim: QPixmap | None = None
        self._mode: str = "sim"  # sim, bw, orig, split
        self._zoom: float = 0.0  # 0 = fit
        self._split_x: float = 0.5
        self._dragging_split = False

    def set_images(self, orig: QPixmap | None, bw: QPixmap | None, sim: QPixmap | None) -> None:
        self._orig = orig
        self._bw = bw
        self._sim = sim
        self.update()

    def set_mode(self, mode: str) -> None:
        self._mode = mode
        self.update()

    def set_zoom(self, zoom: float) -> None:
        self._zoom = zoom
        self.update()

    def _target_rect(self, pm: QPixmap) -> QRect:
        margin = 20
        avail_w = max(1, self.width() - 2 * margin)
        avail_h = max(1, self.height() - 2 * margin)
        scale = min(avail_w / pm.width(), avail_h / pm.height()) if self._zoom <= 0 else self._zoom
        tw = max(1, int(pm.width() * scale))
        th = max(1, int(pm.height() * scale))
        x = (self.width() - tw) // 2
        y = (self.height() - th) // 2
        return QRect(x, y, tw, th)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0d0f13"))

        pm_main = self._sim or self._bw or self._orig
        if pm_main is None:
            p.setPen(QColor("#6e788c"))
            p.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "Drop an image here, press Ctrl+V to paste,\nor click 'Open Image'",
            )
            return

        rect = self._target_rect(pm_main)
        # Paper drop shadow
        p.fillRect(rect.adjusted(5, 5, 5, 5), QColor(0, 0, 0, 120))

        if self._mode == "orig" and self._orig:
            p.drawPixmap(rect, self._orig)
        elif self._mode == "bw" and self._bw:
            p.drawPixmap(rect, self._bw)
        elif self._mode == "split" and self._orig and self._sim:
            p.drawPixmap(rect, self._sim)
            split_px = rect.left() + int(rect.width() * self._split_x)
            p.save()
            p.setClipRect(QRect(rect.left(), rect.top(), split_px - rect.left(), rect.height()))
            p.drawPixmap(rect, self._orig)
            p.restore()
            pen = QPen(QColor("#4f82ff"), 2)
            p.setPen(pen)
            p.drawLine(split_px, rect.top(), split_px, rect.bottom())
            # Labels
            p.setPen(QColor("#ffffff"))
            p.fillRect(rect.left() + 8, rect.top() + 8, 66, 22, QColor(0, 0, 0, 165))
            p.drawText(rect.left() + 14, rect.top() + 23, "Preproc")
            p.fillRect(rect.right() - 82, rect.top() + 8, 74, 22, QColor(0, 0, 0, 165))
            p.drawText(rect.right() - 76, rect.top() + 23, "Thermal")
        else:
            p.drawPixmap(rect, pm_main)

        p.setPen(QPen(QColor("#2c3240"), 1))
        p.drawRect(rect)

    def mousePressEvent(self, event) -> None:
        if self._mode == "split" and event.button() == Qt.MouseButton.LeftButton:
            self._dragging_split = True
            self._update_split(event.position().toPoint())

    def mouseMoveEvent(self, event) -> None:
        if self._dragging_split:
            self._update_split(event.position().toPoint())

    def mouseReleaseEvent(self, _event) -> None:
        self._dragging_split = False

    def _update_split(self, pos: QPoint) -> None:
        pm = self._sim or self._bw or self._orig
        if not pm:
            return
        r = self._target_rect(pm)
        if r.width() > 0:
            self._split_x = max(0.02, min(0.98, (pos.x() - r.left()) / r.width()))
            self.update()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        for url in event.mimeData().urls():
            p = Path(url.toLocalFile())
            if p.is_file():
                self.file_dropped.emit(p)
                break


# ---------------------------------------------------------------------------
# Labeled Slider Helper
# ---------------------------------------------------------------------------


class FloatSlider(QWidget):
    value_changed = Signal(float)

    def __init__(
        self, min_v: float, max_v: float, step: float, initial: float, suffix: str = ""
    ) -> None:
        super().__init__()
        self._min = min_v
        self._step = step
        self._suffix = suffix

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setRange(0, int(round((max_v - min_v) / step)))
        self._label = QLabel()
        self._label.setFixedWidth(48)
        self._label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        lay.addWidget(self._slider, 1)
        lay.addWidget(self._label)

        self.set_value(initial)
        self._slider.valueChanged.connect(self._on_change)

    def _on_change(self, raw: int) -> None:
        v = self._min + raw * self._step
        self._label.setText(
            f"{v:.2f}{self._suffix}" if self._step < 1 else f"{int(round(v))}{self._suffix}"
        )
        self.value_changed.emit(v)

    def value(self) -> float:
        return self._min + self._slider.value() * self._step

    def set_value(self, v: float) -> None:
        raw = int(round((v - self._min) / self._step))
        self._slider.blockSignals(True)
        self._slider.setValue(raw)
        self._slider.blockSignals(False)
        self._label.setText(
            f"{v:.2f}{self._suffix}" if self._step < 1 else f"{int(round(v))}{self._suffix}"
        )


# ---------------------------------------------------------------------------
# Main Window
# ---------------------------------------------------------------------------


class PaperangStudioWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Paperang P2 Studio — Thermal Print & Halftoning Lab")
        self.resize(1240, 820)

        self._source_image: Image.Image | None = None
        self._current_bw: np.ndarray | None = None
        self._params = replace(PRESETS["Portrait (Thermal Optimal)"])
        self._render_req_id = 0
        self._render_worker: RenderWorker | None = None
        self._render_pending = False
        self._printer_worker: PrinterWorker | None = None
        self._active_tab = 0
        self._camera: QCamera | None = None
        self._capture_session: QMediaCaptureSession | None = None
        self._video_sink: QVideoSink | None = None
        self._last_webcam_frame: Image.Image | None = None
        self._cam_timer_ok = True
        self._cam_throttle = QTimer(self)
        self._cam_throttle.setSingleShot(True)
        self._cam_throttle.setInterval(120)
        self._cam_throttle.timeout.connect(self._on_cam_throttle_ready)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(70)
        self._debounce.timeout.connect(self._trigger_render)

        self._build_ui()
        self._bind_shortcuts()
        self._refresh_printer_info()

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        main_v = QVBoxLayout(root)
        main_v.setContentsMargins(10, 10, 10, 8)
        main_v.setSpacing(8)

        # --- Top Printer Bar ---
        top = QFrame()
        top.setStyleSheet(
            "QFrame { background: #1a1e26; border: 1px solid #2b303c; border-radius: 8px; }"
        )
        top_l = QHBoxLayout(top)
        top_l.setContentsMargins(10, 7, 10, 7)

        self._transport_combo = QComboBox()
        self._transport_combo.addItem("Auto (USB → BLE)", "auto")
        self._transport_combo.addItem("USB (VID 4348)", "usb")
        self._transport_combo.addItem("Bluetooth LE", "ble")

        self._btn_refresh = QPushButton("Check Printer")
        self._btn_refresh.clicked.connect(self._refresh_printer_info)

        self._status_pill = QLabel("Checking printer...")
        self._status_pill.setStyleSheet("color: #9ba5b8; font-weight: 600; padding: 0 8px;")

        self._density_slider = FloatSlider(10, 100, 1, 95, "%")
        self._density_slider.setFixedWidth(180)
        self._density_slider.value_changed.connect(lambda _v: self._schedule_render())

        self._btn_feed = QPushButton("Feed Paper")
        self._btn_feed.clicked.connect(self._on_feed)

        top_l.addWidget(QLabel("Link:"))
        top_l.addWidget(self._transport_combo)
        top_l.addWidget(self._btn_refresh)
        top_l.addWidget(self._status_pill, 1)
        top_l.addWidget(QLabel("Heat:"))
        top_l.addWidget(self._density_slider)
        top_l.addWidget(self._btn_feed)
        main_v.addWidget(top)

        # --- Body: Canvas (left) + Controls (right) ---
        body = QHBoxLayout()
        body.setSpacing(10)

        # Left column: view toolbar + canvas + metrics
        left_v = QVBoxLayout()
        left_v.setSpacing(6)

        view_bar = QHBoxLayout()
        btn_open = QPushButton("Open Image...")
        btn_open.clicked.connect(self._on_open_image)
        btn_paste = QPushButton("Paste (Ctrl+V)")
        btn_paste.clicked.connect(self._on_paste_image)
        view_bar.addWidget(btn_open)
        view_bar.addWidget(btn_paste)
        view_bar.addStretch(1)

        self._mode_group = QButtonGroup(self)
        for label, mode in [
            ("Thermal Sim", "sim"),
            ("1-Bit Dots", "bw"),
            ("Preproc", "orig"),
            ("Split", "split"),
        ]:
            b = QPushButton(label)
            b.setCheckable(True)
            if mode == "sim":
                b.setChecked(True)
            b.clicked.connect(lambda _chk, m=mode: self._canvas.set_mode(m))
            self._mode_group.addButton(b)
            view_bar.addWidget(b)

        view_bar.addSpacing(8)
        for label, z in [("Fit", 0.0), ("100%", 1.0), ("200%", 2.0)]:
            b = QPushButton(label)
            b.setMinimumWidth(56)
            b.clicked.connect(lambda _chk, zv=z: self._canvas.set_zoom(zv))
            view_bar.addWidget(b)

        left_v.addLayout(view_bar)

        self._canvas = PreviewCanvas()
        self._canvas.file_dropped.connect(self.load_image_path)
        left_v.addWidget(self._canvas, 1)

        self._metrics_lbl = QLabel("576 px wide (48.8 mm @ 300 DPI) • No image loaded")
        self._metrics_lbl.setStyleSheet("color: #8c96aa; font-size: 12px;")
        left_v.addWidget(self._metrics_lbl)

        body.addLayout(left_v, 1)

        # Right column: Tabbed controls
        self._tabs = QTabWidget()
        self._tabs.setFixedWidth(410)
        self._tabs.currentChanged.connect(self._on_tab_changed)
        self._tabs.addTab(self._build_photo_tab(), "Photo Lab")
        self._tabs.addTab(self._build_text_tab(), "Text / Card")
        self._tabs.addTab(self._build_calib_tab(), "Calibration")
        self._tabs.addTab(self._build_webcam_tab(), "Webcam")
        body.addWidget(self._tabs)

        main_v.addLayout(body, 1)

        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        self._status_bar.showMessage("Ready")

    def _build_photo_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(8)

        # Presets & Algorithm
        g_algo = QGroupBox("Halftoning Algorithm")
        f_algo = QFormLayout(g_algo)

        self._preset_combo = QComboBox()
        for name in PRESETS:
            self._preset_combo.addItem(name)
        self._preset_combo.currentTextChanged.connect(self._apply_preset)
        f_algo.addRow("Preset:", self._preset_combo)

        self._algo_combo = QComboBox()
        for key, label in ALGORITHMS:
            self._algo_combo.addItem(label, key)
        self._algo_combo.currentIndexChanged.connect(self._on_control_changed)
        f_algo.addRow("Algorithm:", self._algo_combo)
        v.addWidget(g_algo)

        # Tone & Thermal Physics
        g_tone = QGroupBox("Tone && Thermal Compensation")
        f_tone = QFormLayout(g_tone)

        self._s_gamma = FloatSlider(0.60, 2.20, 0.02, self._params.gamma)
        self._s_bright = FloatSlider(0.50, 1.50, 0.02, self._params.brightness)
        self._s_contrast = FloatSlider(0.50, 2.00, 0.02, self._params.contrast)
        self._s_sharp = FloatSlider(0.00, 3.00, 0.05, self._params.sharpness)
        self._s_clahe = FloatSlider(0.00, 1.00, 0.02, self._params.clahe)
        self._s_hyst = FloatSlider(0.00, 0.60, 0.02, self._params.hysteresis_comp)
        self._s_dotgain = FloatSlider(0.00, 0.50, 0.02, self._params.dot_gain)

        for lbl, sl in [
            ("Gamma (Midtone):", self._s_gamma),
            ("Brightness:", self._s_bright),
            ("Contrast:", self._s_contrast),
            ("Sharpness:", self._s_sharp),
            ("Local CLAHE:", self._s_clahe),
            ("Hysteresis Comp:", self._s_hyst),
            ("Dot Gain Model:", self._s_dotgain),
        ]:
            sl.value_changed.connect(lambda _val: self._on_control_changed())
            f_tone.addRow(lbl, sl)
        v.addWidget(g_tone)

        # Transforms & Options
        g_opt = QGroupBox("Options && Transform")
        opt_v = QVBoxLayout(g_opt)
        chk_row = QHBoxLayout()
        self._chk_autolevels = QCheckBox("Auto Levels")
        self._chk_autolevels.setChecked(self._params.auto_levels)
        self._chk_invert = QCheckBox("Invert")
        self._chk_border = QCheckBox("Border")
        for c in (self._chk_autolevels, self._chk_invert, self._chk_border):
            c.toggled.connect(self._on_control_changed)
            chk_row.addWidget(c)
        opt_v.addLayout(chk_row)

        rot_row = QHBoxLayout()
        b_ccw = QPushButton("↺ Rotate -90°")
        b_cw = QPushButton("↻ Rotate +90°")
        b_exp = QPushButton("Save 1-Bit PNG")
        b_ccw.clicked.connect(lambda: self._rotate(-90))
        b_cw.clicked.connect(lambda: self._rotate(90))
        b_exp.clicked.connect(self._on_export_png)
        rot_row.addWidget(b_ccw)
        rot_row.addWidget(b_cw)
        rot_row.addWidget(b_exp)
        opt_v.addLayout(rot_row)
        v.addWidget(g_opt)

        # Print action
        p_row = QHBoxLayout()
        p_row.addWidget(QLabel("Feed lines:"))
        self._spin_feed = QSpinBox()
        self._spin_feed.setRange(0, 400)
        self._spin_feed.setValue(140)
        p_row.addWidget(self._spin_feed)
        p_row.addStretch(1)
        v.addLayout(p_row)

        self._btn_print_photo = QPushButton("PRINT PHOTO TO PAPERANG P2")
        self._btn_print_photo.setObjectName("PrintBtn")
        self._btn_print_photo.clicked.connect(self._on_print_current)
        v.addWidget(self._btn_print_photo)
        v.addStretch(1)

        scroll.setWidget(w)
        return scroll

    def _build_text_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(8)

        f = QFormLayout()
        self._txt_header = QLineEdit()
        self._txt_header.setPlaceholderText("Optional inverted title banner...")
        self._txt_header.textChanged.connect(self._render_text_preview)
        f.addRow("Banner:", self._txt_header)

        self._txt_size = FloatSlider(18, 64, 2, 34, "px")
        self._txt_size.value_changed.connect(lambda _v: self._render_text_preview())
        f.addRow("Font Size:", self._txt_size)

        self._txt_align = QComboBox()
        self._txt_align.addItems(["left", "center", "right"])
        self._txt_align.currentTextChanged.connect(self._render_text_preview)
        f.addRow("Align:", self._txt_align)
        v.addLayout(f)

        row = QHBoxLayout()
        self._txt_bold = QCheckBox("Bold")
        self._txt_border = QCheckBox("Border")
        self._txt_border.setChecked(True)
        self._txt_bold.toggled.connect(self._render_text_preview)
        self._txt_border.toggled.connect(self._render_text_preview)
        row.addWidget(self._txt_bold)
        row.addWidget(self._txt_border)
        row.addStretch(1)
        v.addLayout(row)

        self._txt_body = QPlainTextEdit()
        self._txt_body.setPlaceholderText("Type your note, checklist, or label here...")
        self._txt_body.setPlainText(
            "Paperang P2 Studio\n300 DPI Thermal Printer\nUSB + Bluetooth LE Ready!"
        )
        self._txt_body.textChanged.connect(self._render_text_preview)
        v.addWidget(self._txt_body, 1)

        self._btn_print_text = QPushButton("PRINT TEXT CARD")
        self._btn_print_text.setObjectName("PrintBtn")
        self._btn_print_text.clicked.connect(self._on_print_current)
        v.addWidget(self._btn_print_text)
        return w

    def _build_calib_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(10)

        lbl = QLabel(
            "<b>Thermal Calibration & Algorithm Benchmark</b><br><br>"
            "1. <b>Heat Density Ramp</b> prints 7 bands from 20% to 100% heat density "
            "(solid black, 50% checker, 1px vertical &amp; horizontal hysteresis lines) "
            "so you can pick the ideal heat setting for your paper roll.<br><br>"
            "2. <b>4-Algorithm Comparison</b> slices the center of your loaded photo "
            "and prints Dot-Gain ED, Atkinson, Floyd-Steinberg, and Blue Noise back-to-back."
        )
        lbl.setWordWrap(True)
        v.addWidget(lbl)

        btn_ramp = QPushButton("Print Heat-Density Ramp (20%–100%)")
        btn_ramp.setObjectName("PrintBtn")
        btn_ramp.clicked.connect(self._on_print_calibration_ramp)
        v.addWidget(btn_ramp)

        btn_cmp = QPushButton("Print 4-Algorithm Comparison Strip (Loaded Photo)")
        btn_cmp.clicked.connect(self._on_print_algo_comparison)
        v.addWidget(btn_cmp)

        v.addStretch(1)
        return w

    def _build_webcam_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(10)

        g_cam = QGroupBox("Camera")
        f_cam = QFormLayout(g_cam)

        cam_row = QHBoxLayout()
        self._cam_combo = QComboBox()
        btn_rescan = QPushButton("Refresh")
        btn_rescan.clicked.connect(self._refresh_cameras)
        cam_row.addWidget(self._cam_combo, 1)
        cam_row.addWidget(btn_rescan)
        f_cam.addRow("Device:", cam_row)

        self._chk_cam_mirror = QCheckBox("Mirror horizontally")
        self._chk_cam_mirror.setChecked(True)
        self._chk_cam_live_thermal = QCheckBox("Live thermal halftone preview")
        self._chk_cam_live_thermal.setChecked(True)
        f_cam.addRow(self._chk_cam_mirror)
        f_cam.addRow(self._chk_cam_live_thermal)
        v.addWidget(g_cam)

        self._btn_cam_toggle = QPushButton("Start Camera")
        self._btn_cam_toggle.setCheckable(True)
        self._btn_cam_toggle.toggled.connect(self._on_toggle_camera)
        v.addWidget(self._btn_cam_toggle)

        self._cam_status_lbl = QLabel("Camera stopped. Uses Photo Lab halftoning settings.")
        self._cam_status_lbl.setWordWrap(True)
        self._cam_status_lbl.setStyleSheet("color: #8c96aa; font-size: 12px;")
        v.addWidget(self._cam_status_lbl)

        self._btn_cam_snap = QPushButton("Capture to Photo Lab")
        self._btn_cam_snap.clicked.connect(self._on_capture_to_photo_lab)
        v.addWidget(self._btn_cam_snap)

        self._btn_print_cam = QPushButton("PRINT WEBCAM FRAME")
        self._btn_print_cam.setObjectName("PrintBtn")
        self._btn_print_cam.clicked.connect(self._on_print_current)
        v.addWidget(self._btn_print_cam)

        v.addStretch(1)
        self._refresh_cameras()
        return w

    def _refresh_cameras(self) -> None:
        self._cam_combo.clear()
        devices = QMediaDevices.videoInputs()
        for dev in devices:
            self._cam_combo.addItem(dev.description(), dev)
        if not devices:
            self._cam_combo.addItem("No cameras found", None)

    def _on_cam_throttle_ready(self) -> None:
        self._cam_timer_ok = True

    def _on_toggle_camera(self, start: bool) -> None:
        if start:
            self._start_camera()
        else:
            self._stop_camera()

    def _start_camera(self) -> None:
        dev = self._cam_combo.currentData()
        if dev is None:
            self._btn_cam_toggle.blockSignals(True)
            self._btn_cam_toggle.setChecked(False)
            self._btn_cam_toggle.blockSignals(False)
            self._cam_status_lbl.setText("No camera device available.")
            return
        self._stop_camera()
        self._video_sink = QVideoSink(self)
        self._video_sink.videoFrameChanged.connect(self._on_video_frame)
        self._camera = QCamera(dev, self)
        self._camera.errorOccurred.connect(self._on_camera_error)
        self._capture_session = QMediaCaptureSession(self)
        self._capture_session.setCamera(self._camera)
        self._capture_session.setVideoSink(self._video_sink)
        self._cam_timer_ok = True
        self._camera.start()
        self._btn_cam_toggle.setText("Stop Camera")
        self._cam_status_lbl.setText(f"Live: {dev.description()}")
        self._status_bar.showMessage(f"Webcam started: {dev.description()}")

    def _stop_camera(self) -> None:
        if self._camera is not None:
            self._camera.stop()
            self._camera.deleteLater()
            self._camera = None
        if self._capture_session is not None:
            self._capture_session.setCamera(None)
            self._capture_session.setVideoSink(None)
            self._capture_session.deleteLater()
            self._capture_session = None
        if self._video_sink is not None:
            self._video_sink.deleteLater()
            self._video_sink = None
        if hasattr(self, "_btn_cam_toggle"):
            self._btn_cam_toggle.blockSignals(True)
            self._btn_cam_toggle.setChecked(False)
            self._btn_cam_toggle.setText("Start Camera")
            self._btn_cam_toggle.blockSignals(False)
        if hasattr(self, "_cam_status_lbl"):
            self._cam_status_lbl.setText("Camera stopped. Uses Photo Lab halftoning settings.")

    def _on_camera_error(self, _error, error_string: str) -> None:
        self._stop_camera()
        self._cam_status_lbl.setText(f"Camera error: {error_string}")
        self._status_bar.showMessage(f"Camera error: {error_string}")

    def _on_video_frame(self, frame: QVideoFrame) -> None:
        if self._active_tab != 3 or not self._cam_timer_ok or not frame.isValid():
            return
        if self._chk_cam_live_thermal.isChecked() and (
            self._render_worker is not None and self._render_worker.isRunning()
        ):
            return
        qimg = frame.toImage()
        if qimg.isNull():
            return
        img = ImageQt.fromqimage(qimg).convert("RGB")
        if self._chk_cam_mirror.isChecked():
            img = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        self._last_webcam_frame = img
        self._cam_timer_ok = False
        self._cam_throttle.start()

        if self._chk_cam_live_thermal.isChecked():
            self._render_req_id += 1
            req_id = self._render_req_id
            params = self._read_params()
            density = int(self._density_slider.value())
            worker = RenderWorker(img, params, density, req_id)
            worker.rendered.connect(self._on_render_done)
            worker.failed.connect(lambda err: self._status_bar.showMessage(f"Render error: {err}"))
            worker.finished.connect(self._on_render_thread_finished)
            self._render_worker = worker
            worker.start()
        else:
            rgb = np.asarray(img)
            pm = numpy_to_qpixmap(rgb)
            self._canvas.set_images(pm, pm, pm)

    def _on_capture_to_photo_lab(self) -> None:
        if self._last_webcam_frame is None:
            QMessageBox.information(self, "No Frame", "Start the camera first to capture a frame.")
            return
        self._source_image = self._last_webcam_frame.copy()
        self._stop_camera()
        self._tabs.setCurrentIndex(0)
        self._schedule_render()
        self._status_bar.showMessage("Captured webcam frame to Photo Lab")

    def closeEvent(self, event) -> None:
        self._stop_camera()
        super().closeEvent(event)

    def _bind_shortcuts(self) -> None:
        QShortcut(QKeySequence.StandardKey.Paste, self, activated=self._on_paste_image)
        QShortcut(QKeySequence.StandardKey.Open, self, activated=self._on_open_image)

    # --- State & Rendering ---

    def _read_params(self) -> ProcessParams:
        return ProcessParams(
            algorithm=self._algo_combo.currentData(),
            brightness=self._s_bright.value(),
            contrast=self._s_contrast.value(),
            gamma=self._s_gamma.value(),
            sharpness=self._s_sharp.value(),
            clahe=self._s_clahe.value(),
            auto_levels=self._chk_autolevels.isChecked(),
            hysteresis_comp=self._s_hyst.value(),
            dot_gain=self._s_dotgain.value(),
            invert=self._chk_invert.isChecked(),
            rotate=self._params.rotate,
            border=self._chk_border.isChecked(),
        )

    def _apply_preset(self, name: str) -> None:
        p = PRESETS[name]
        self._params = replace(p, rotate=self._params.rotate)
        idx = self._algo_combo.findData(p.algorithm)
        if idx >= 0:
            self._algo_combo.blockSignals(True)
            self._algo_combo.setCurrentIndex(idx)
            self._algo_combo.blockSignals(False)
        self._s_gamma.set_value(p.gamma)
        self._s_bright.set_value(p.brightness)
        self._s_contrast.set_value(p.contrast)
        self._s_sharp.set_value(p.sharpness)
        self._s_clahe.set_value(p.clahe)
        self._s_hyst.set_value(p.hysteresis_comp)
        self._s_dotgain.set_value(p.dot_gain)
        self._chk_autolevels.setChecked(p.auto_levels)
        self._schedule_render()

    def _on_control_changed(self) -> None:
        self._params = self._read_params()
        self._schedule_render()

    def _rotate(self, delta: int) -> None:
        self._params = replace(self._params, rotate=(self._params.rotate + delta) % 360)
        self._schedule_render()

    def _on_tab_changed(self, idx: int) -> None:
        prev = self._active_tab
        self._active_tab = idx
        if prev == 3 and idx != 3:
            self._stop_camera()
        if idx == 0:
            self._schedule_render()
        elif idx == 1:
            self._render_text_preview()
        elif idx == 2:
            _, prev_bw = build_calibration_bands()
            self._current_bw = prev_bw
            sim = simulate_thermal_print(
                prev_bw, dot_gain=self._s_dotgain.value(), density=int(self._density_slider.value())
            )
            self._canvas.set_images(
                numpy_to_qpixmap(prev_bw), numpy_to_qpixmap(prev_bw), numpy_to_qpixmap(sim)
            )
            self._update_metrics(prev_bw.shape[0])
        elif idx == 3 and not self._btn_cam_toggle.isChecked():
            self._btn_cam_toggle.setChecked(True)

    def _schedule_render(self) -> None:
        if self._active_tab == 0 and self._source_image is not None:
            self._debounce.start()
        elif self._active_tab == 1:
            self._render_text_preview()

    def _trigger_render(self) -> None:
        if self._source_image is None:
            return
        # Never drop a running QThread (Qt aborts the process). Run one render at a
        # time and coalesce slider moves that arrive meanwhile into one re-render.
        if self._render_worker is not None and self._render_worker.isRunning():
            self._render_pending = True
            return
        self._render_pending = False
        self._render_req_id += 1
        req_id = self._render_req_id
        params = self._read_params()
        density = int(self._density_slider.value())
        self._status_bar.showMessage(f"Rendering ({params.algorithm})...")
        worker = RenderWorker(self._source_image.copy(), params, density, req_id)
        worker.rendered.connect(self._on_render_done)
        worker.failed.connect(lambda err: self._status_bar.showMessage(f"Render error: {err}"))
        worker.finished.connect(self._on_render_thread_finished)
        self._render_worker = worker
        worker.start()

    def _on_render_thread_finished(self) -> None:
        worker, self._render_worker = self._render_worker, None
        if worker is not None:
            worker.deleteLater()
        if self._render_pending:
            self._trigger_render()

    def _on_render_done(
        self, orig_u8: np.ndarray, bw: np.ndarray, sim: np.ndarray, req_id: int
    ) -> None:
        if req_id != self._render_req_id:
            return
        self._current_bw = bw
        self._canvas.set_images(
            numpy_to_qpixmap(orig_u8),
            numpy_to_qpixmap(bw),
            numpy_to_qpixmap(sim),
        )
        self._update_metrics(bw.shape[0])
        self._status_bar.showMessage("Preview updated")

    def _render_text_preview(self) -> None:
        bw = render_text_bw(
            self._txt_body.toPlainText(),
            font_size=int(self._txt_size.value()),
            bold=self._txt_bold.isChecked(),
            align=self._txt_align.currentText(),
            border=self._txt_border.isChecked(),
            invert_header=self._txt_header.text(),
        )
        self._current_bw = bw
        sim = simulate_thermal_print(bw, dot_gain=0.18, density=int(self._density_slider.value()))
        pm = numpy_to_qpixmap(bw)
        self._canvas.set_images(pm, pm, numpy_to_qpixmap(sim))
        self._update_metrics(bw.shape[0])

    def _update_metrics(self, height_px: int) -> None:
        mm_w = WIDTH_PX / 300.0 * 25.4
        mm_h = height_px / 300.0 * 25.4
        kb = (height_px * (WIDTH_PX // 8)) / 1024.0
        self._metrics_lbl.setText(
            f"{WIDTH_PX} × {height_px} px  •  "
            f"{mm_w:.1f} × {mm_h:.1f} mm @ 300 DPI  •  {kb:.1f} KB raster"
        )

    # --- File / Clipboard ---

    def load_image_path(self, path: Path) -> None:
        try:
            self._source_image = Image.open(path).convert("RGB")
            self._tabs.setCurrentIndex(0)
            self._schedule_render()
            self._status_bar.showMessage(f"Loaded {path.name}")
        except Exception as e:
            QMessageBox.warning(self, "Open Error", f"Could not open image:\n{e}")

    def _on_open_image(self) -> None:
        fname, _ = QFileDialog.getOpenFileName(
            self,
            "Open Image",
            "",
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif);;All Files (*)",
        )
        if fname:
            self.load_image_path(Path(fname))

    def _on_paste_image(self) -> None:
        cb = QApplication.clipboard()
        qimg = cb.image()
        if qimg.isNull():
            self._status_bar.showMessage("Clipboard does not contain an image")
            return
        self._source_image = ImageQt.fromqimage(qimg).convert("RGB")
        self._tabs.setCurrentIndex(0)
        self._schedule_render()
        self._status_bar.showMessage("Pasted image from clipboard")

    def _on_export_png(self) -> None:
        if self._current_bw is None:
            return
        fname, _ = QFileDialog.getSaveFileName(
            self, "Save 1-Bit PNG", "thermal_halftone.png", "PNG (*.png)"
        )
        if fname:
            Image.fromarray(self._current_bw, mode="L").save(fname)
            self._status_bar.showMessage(f"Saved {fname}")

    # --- Printer Actions ---

    def _set_busy(self, busy: bool, msg: str = "") -> None:
        for b in (
            self._btn_print_photo,
            self._btn_print_text,
            self._btn_print_cam,
            self._btn_feed,
            self._btn_refresh,
        ):
            b.setEnabled(not busy)
        if msg:
            self._status_bar.showMessage(msg)

    def _run_printer_task(self, coro_fn, on_done, busy_msg: str) -> None:
        if self._printer_worker is not None and self._printer_worker.isRunning():
            return
        self._set_busy(True, busy_msg)
        w = PrinterWorker(coro_fn)

        def _ok(res):
            self._set_busy(False)
            on_done(res)

        def _err(err: str):
            self._set_busy(False, f"Printer error: {err}")
            self._status_pill.setText(f"Disconnected ({err[:48]})")
            self._status_pill.setStyleSheet("color: #f87171; font-weight: 600; padding: 0 8px;")

        w.done.connect(_ok)
        w.failed.connect(_err)
        self._printer_worker = w
        w.start()

    def _refresh_printer_info(self) -> None:
        mode = self._transport_combo.currentData()

        async def _query() -> PrinterInfo:
            async with PaperangP2.create(mode) as p:
                return await p.get_info()

        def _done(info: PrinterInfo) -> None:
            self._status_pill.setText(
                f"● {info.transport.upper()}  •  {info.model}  •  "
                f"Bat {info.battery_pct}%  •  FW {info.firmware}"
            )
            self._status_pill.setStyleSheet("color: #4ade80; font-weight: 600; padding: 0 8px;")
            self._status_bar.showMessage(
                f"Connected via {info.transport.upper()} (SN {info.serial})"
            )

        self._run_printer_task(_query, _done, f"Querying printer ({mode})...")

    def _on_feed(self) -> None:
        mode = self._transport_combo.currentData()

        async def _feed() -> str:
            async with PaperangP2.create(mode) as p:
                await p.feed(120)
                return p.transport.name.upper()

        self._run_printer_task(
            _feed,
            lambda tr: self._status_bar.showMessage(f"Fed 120 lines via {tr}"),
            "Feeding paper...",
        )

    def _on_print_current(self) -> None:
        if (
            self._active_tab == 3
            and not self._chk_cam_live_thermal.isChecked()
            and self._last_webcam_frame is not None
        ):
            pre = preprocess_image(self._last_webcam_frame, self._read_params())
            self._current_bw = halftone(pre, self._read_params())
        if self._current_bw is None:
            QMessageBox.information(self, "Nothing to Print", "Load an image or enter text first.")
            return
        raster = bw_to_raster(self._current_bw)
        density = int(self._density_slider.value())
        feed_lines = self._spin_feed.value()
        mode = self._transport_combo.currentData()

        async def _do_print() -> str:
            async with PaperangP2.create(mode) as p:
                await p.print_raster(raster, feed_lines=feed_lines, density=density)
                return p.transport.name.upper()

        self._run_printer_task(
            _do_print,
            lambda tr: self._status_bar.showMessage(f"Printed successfully via {tr}!"),
            f"Printing ({len(raster) // 1024} KB)...",
        )

    def _on_print_calibration_ramp(self) -> None:
        bands, _ = build_calibration_bands()
        mode = self._transport_combo.currentData()

        async def _do_calib() -> str:
            async with PaperangP2.create(mode) as p:
                await p.print_density_bands(bands, feed_lines=140)
                await p.set_density(int(self._density_slider.value()))
                return p.transport.name.upper()

        self._run_printer_task(
            _do_calib,
            lambda tr: self._status_bar.showMessage(f"Printed heat-density ramp via {tr}!"),
            "Printing heat-density calibration ramp...",
        )

    def _on_print_algo_comparison(self) -> None:
        if self._source_image is None:
            QMessageBox.information(self, "No Photo", "Load a photo in the Photo Lab tab first.")
            return

        base_p = self._read_params()
        pre = preprocess_image(self._source_image, base_p)
        # Take a 160px center crop slice
        h = pre.shape[0]
        y0 = max(0, h // 2 - 80)
        crop = pre[y0 : min(h, y0 + 160), :]

        font = _load_font(22, bold=True)
        strips: list[np.ndarray] = []
        for key, label in [
            ("dot_gain_ed", "1. DOT-GAIN ED"),
            ("atkinson", "2. ATKINSON"),
            ("floyd", "3. FLOYD-STEINBERG"),
            ("blue_noise", "4. BLUE NOISE"),
        ]:
            hdr = Image.new("L", (WIDTH_PX, 32), 0)
            ImageDraw.Draw(hdr).text((12, 16), label, fill=255, font=font, anchor="lm")
            strips.append(np.where(np.asarray(hdr) >= 128, 255, 0).astype(np.uint8))
            strips.append(halftone(crop, replace(base_p, algorithm=key)))

        combined = np.vstack(strips)
        raster = bw_to_raster(combined)
        density = int(self._density_slider.value())
        mode = self._transport_combo.currentData()

        async def _do_cmp() -> str:
            async with PaperangP2.create(mode) as p:
                await p.print_raster(raster, feed_lines=140, density=density)
                return p.transport.name.upper()

        self._run_printer_task(
            _do_cmp,
            lambda tr: self._status_bar.showMessage(f"Printed 4-algorithm comparison via {tr}!"),
            "Printing 4-algorithm comparison strip...",
        )


def launch(initial_image: Path | None = None) -> None:
    app = QApplication(sys.argv)
    app.setStyleSheet(DARK_QSS)
    icon_path = Path(__file__).resolve().parent / "icon.png"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    win = PaperangStudioWindow()
    if initial_image and initial_image.is_file():
        win.load_image_path(initial_image)
    win.show()
    sys.exit(app.exec())
