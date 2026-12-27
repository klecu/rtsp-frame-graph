#!/usr/bin/env python3
"""Compare RTSP camera measurements and inspect live video."""

import argparse
from bisect import bisect_left, bisect_right
from datetime import datetime
from itertools import islice
from operator import itemgetter
from pathlib import Path
import signal
import sys
from threading import Condition, Thread
from time import monotonic
from urllib.parse import unquote, urlsplit, urlunsplit

import numpy as np
import pyqtgraph as pg
from PySide6 import __version__ as pyside_version
from PySide6.QtCore import QEvent, QRectF, QRegularExpression, QSettings, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontDatabase, QImage, QPixmap, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QGraphicsItem, QGraphicsPixmapItem, QGraphicsScene,
    QGraphicsView, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QPlainTextEdit, QPushButton, QSplitter, QStackedLayout, QStyle, QToolButton, QVBoxLayout, QWidget,
)

from capture import (BITRATE_SAMPLE_SECONDS, DEFAULT_BITRATE_PERIOD, MAX_MANUAL_BITRATE_PERIOD,
                     Camera, ConnectionInputError, DISPLAY_SECONDS, HISTORY_SECONDS, av,
                     camera_url, remembered_login)
from camera_credentials import credential_service, system_keyring
from graph_exports import GraphRecording, save_graph_snapshot

CAMERAS = ("Camera A", "Camera B")
COLORS = (("#67aaff", "#2b6bb8"), ("#ffae5c", "#a74a0a"))
CODEC_LABELS = {"h264": "H.264", "hevc": "H.265", "av1": "AV1"}


def recording_estimate(bitrate_mbps, days):
    if days is None:
        return ""
    gigabytes = bitrate_mbps * days * 86_400 / 8_000
    return f" · {gigabytes:,.2f} GB / {days:,} d"


class ImageConverter:
    """Convert the most recent submitted frame away from the GUI thread."""

    def __init__(self, size=None):
        self.condition = Condition()
        self.pending = self.result = None
        self.closed = False
        self.size = size
        self.thread = Thread(target=self.run, name="Video image conversion")
        self.thread.start()

    def submit(self, attempt, frame):
        with self.condition:
            self.pending = (attempt, frame)
            self.condition.notify()

    def take(self):
        with self.condition:
            result, self.result = self.result, None
            return result

    def close(self):
        with self.condition:
            self.closed = True
            self.pending = self.result = None
            self.condition.notify()

    def run(self):
        reformatter = av.video.reformatter.VideoReformatter() if self.size is not None else None
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending is not None)
                if self.closed:
                    return
                (attempt, frame), self.pending = self.pending, None
            try:
                if reformatter is not None:
                    width, height = self.size
                    scale = min(width / frame.width, height / frame.height)
                    scaled = reformatter.reformat(
                        frame, width=max(1, round(frame.width * scale)),
                        height=max(1, round(frame.height * scale)), format="rgba")
                    pixels = scaled.to_ndarray()
                else:
                    pixels = frame.to_ndarray(format="rgba")
                result = (attempt, pixels, "")
            except (av.FFmpegError, ValueError):
                result = (attempt, None, "Could not convert the decoded frame")
            with self.condition:
                if not self.closed:
                    self.result = result


class CameraThumbnail(QWidget):
    popout_requested = Signal()

    def __init__(self, camera):
        super().__init__()
        self.camera = camera
        self.converter = None
        self.hovered = False
        self.setFixedSize(144, 81)
        self.setAccessibleName("Camera thumbnail")
        self.image = QLabel("No thumbnail", alignment=Qt.AlignmentFlag.AlignCenter)
        self.image.setStyleSheet("background: #171a1f; color: #dce3ec; border-radius: 3px;")

        self.actions = QWidget()
        buttons = QHBoxLayout(self.actions)
        buttons.setContentsMargins(4, 4, 4, 4)
        buttons.setSpacing(4)
        buttons.addStretch()
        self.refresh_button = QToolButton(toolTip="Refresh thumbnail", accessibleName="Refresh thumbnail")
        self.refresh_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload))
        self.refresh_button.clicked.connect(self.request_frame)
        self.popout_button = QToolButton(text="↗", toolTip="Open live view", accessibleName="Open live view")
        self.popout_button.clicked.connect(self.popout_requested.emit)
        for button in (self.refresh_button, self.popout_button):
            button.setFixedSize(28, 26)
            buttons.addWidget(button, alignment=Qt.AlignmentFlag.AlignBottom)

        layers = QStackedLayout(self)
        layers.setStackingMode(QStackedLayout.StackingMode.StackAll)
        layers.addWidget(self.image)
        layers.addWidget(self.actions)
        layers.setCurrentWidget(self.actions)
        self.actions.hide()
        QApplication.instance().focusChanged.connect(self.update_actions)

    def enterEvent(self, event):
        super().enterEvent(event)
        self.hovered = True
        self.update_actions()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.hovered = False
        self.update_actions()

    def update_actions(self):
        focus = QApplication.focusWidget()
        self.actions.setVisible(self.popout_button.isEnabled() and (
            self.hovered or focus is self or (focus is not None and self.isAncestorOf(focus))))

    def request_frame(self):
        if self.camera.status == "Live" and self.camera.attempt is not None:
            self.camera.attempt.thumbnail.subscribe(True)

    def refresh(self):
        attempt = self.camera.attempt if self.camera.status == "Live" else None
        self.refresh_button.setEnabled(attempt is not None)
        self.popout_button.setEnabled(self.camera.enabled)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus if self.camera.enabled else Qt.FocusPolicy.NoFocus)
        self.update_actions()
        if attempt is None:
            return
        frame = attempt.thumbnail.take()
        if frame is not None:
            if self.converter is None:
                self.converter = ImageConverter((2 * self.width(), 2 * self.height()))
            self.converter.submit(attempt, frame)
        if self.converter is None:
            return
        result = self.converter.take()
        if result is None or result[0] is not attempt:
            return
        _, pixels, error = result
        self.image.setToolTip(error)
        if not error:
            height, width, _ = pixels.shape
            image = QImage(pixels.data, width, height, pixels.strides[0], QImage.Format.Format_RGBA8888)
            pixmap = QPixmap.fromImage(image)
            pixmap.setDevicePixelRatio(2)
            self.image.setPixmap(pixmap)

    def clear(self):
        self.image.setText("No thumbnail")
        self.image.setToolTip("")

    def close_converter(self):
        if self.converter is not None:
            self.converter.close()


class VideoViewport(QGraphicsView):
    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.frame_bounds = QRectF()
        self.pixel_ratio = None
        self.picture = QGraphicsPixmapItem()
        self.scene().addItem(self.picture)
        self.setBackgroundBrush(QColor("#131518"))
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.actual_pixels = False
        self.set_mode(False)

    def set_mode(self, actual_pixels):
        self.actual_pixels = actual_pixels
        policy = (Qt.ScrollBarPolicy.ScrollBarAsNeeded if actual_pixels
                  else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(policy)
        self.setVerticalScrollBarPolicy(policy)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag if actual_pixels
                         else QGraphicsView.DragMode.NoDrag)
        self.adjust_scale()

    def adjust_scale(self):
        bounds = self.frame_bounds
        self.pixel_ratio = self.viewport().devicePixelRatioF()
        if self.actual_pixels:
            center = self.mapToScene(self.viewport().rect().center())
            self.resetTransform()
            scale = 1 / self.pixel_ratio
            self.scale(scale, scale)
            self.centerOn(center)
        elif not bounds.isEmpty():
            # Refit from the scene's native image size, including after DPR changes.
            self.resetTransform()
            self.fitInView(bounds, Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.actual_pixels:
            self.adjust_scale()

    def showEvent(self, event):
        super().showEvent(event)
        self.adjust_scale()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            QTimer.singleShot(0, self.adjust_scale)

    def display(self, pixels):
        height, width, _ = pixels.shape
        image = QImage(pixels.data, width, height, pixels.strides[0], QImage.Format.Format_RGBA8888)
        self.picture.setPixmap(QPixmap.fromImage(image))
        bounds = QRectF(0, 0, width, height)
        if bounds != self.frame_bounds:
            self.frame_bounds = bounds
            self.setSceneRect(bounds)
            self.adjust_scale()
        elif self.viewport().devicePixelRatioF() != self.pixel_ratio:
            self.adjust_scale()

    def clear(self):
        self.picture.setPixmap(QPixmap())


class LiveView(QWidget):
    def __init__(self, name, camera, parent):
        flags = (Qt.WindowType.Window | Qt.WindowType.CustomizeWindowHint
                 | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowSystemMenuHint
                 | Qt.WindowType.WindowMaximizeButtonHint | Qt.WindowType.WindowCloseButtonHint)
        super().__init__(parent, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"{name} · Live View")
        self.resize(850, 530)
        self.camera = camera
        self.attempt = None
        self.converter = ImageConverter()
        self.viewport = VideoViewport()

        self.mode = QComboBox()
        self.mode.addItems(["Fit to window", "Actual pixels (1:1)"])
        self.mode.currentIndexChanged.connect(lambda index: self.viewport.set_mode(index == 1))
        self.resolution = QLabel("—")
        self.playback = QLabel()
        toolbar = QHBoxLayout()
        toolbar.addWidget(self.mode)
        toolbar.addWidget(self.resolution)
        toolbar.addStretch()
        toolbar.addWidget(self.playback)
        layout = QVBoxLayout(self)
        layout.addLayout(toolbar)
        layout.addWidget(self.viewport, 1)

        self.camera.set_preview(True)
        self.timer = QTimer(self, interval=16)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def refresh(self):
        attempt = self.camera.attempt if self.camera.status == "Live" else None
        if attempt is not self.attempt:
            self.viewport.clear()
            self.attempt = attempt
            self.playback.setText("Waiting for video")
        if attempt is None:
            status = self.camera.status
            if status.startswith(("Connection lost", "Retry scheduled")):
                status = f"Reconnecting · {status}"
            elif status == "Connecting" and self.resolution.text() != "—":
                status = "Reconnecting"
            if self.playback.text() != status:
                self.playback.setText(status)
            return

        result = self.converter.take()
        if result is not None and result[0] is attempt:
            _, pixels, error = result
            if error:
                self.viewport.clear()
                self.playback.setText(error)
            else:
                self.viewport.display(pixels)
                height, width, _ = pixels.shape
                self.resolution.setText(f"{width} × {height}")
                self.playback.setText("Live")

        frame = attempt.preview.take()
        if frame is not None:
            self.converter.submit(attempt, frame)

    def closeEvent(self, event):
        self.timer.stop()
        self.camera.set_preview(False)
        self.converter.close()
        super().closeEvent(event)


class MetadataView(QWidget):
    def __init__(self, name, camera, parent):
        super().__init__(parent, Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"{name} · Live Metadata")
        self.resize(820, 480)
        self.camera = camera
        self.status = QLabel()
        self.stream = QPlainTextEdit(readOnly=True, maximumBlockCount=400)
        self.stream.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        layout = QVBoxLayout(self)
        layout.addWidget(self.status)
        layout.addWidget(self.stream)
        self.refresh()

    def append_packet(self, packet):
        payload = packet.metadata_payload
        if payload is None:
            return
        body = payload.decode("utf-8", errors="replace").replace("\0", "\\0")
        if len(payload) < packet.size:
            body += f"\n[Showing first {len(payload):,} bytes]"
        self.stream.appendPlainText(f"[{packet.size:,} bytes]\n{body}\n")

    def refresh(self):
        status = self.camera.status
        if status == "Live":
            status = ("Live · Receiving metadata" if self.camera.measurements.has_metadata
                      else "Live · No metadata track detected")
        if self.status.text() != status:
            self.status.setText(status)


class FrameSizeAxis(pg.AxisItem):
    """Label square-root plot coordinates with the original frame sizes."""

    def tickStrings(self, values, scale, spacing):
        return [f"{(value * scale) ** 2:.4g}" for value in values]


class BitrateBars(pg.PlotWidget):
    def __init__(self, background, colors):
        super().__init__(background=background)
        self.setFixedWidth(252)
        self.hideAxis("left")
        self.showAxis("right")
        self.setLabel("right", "Bitrate", units="bps")
        self.getAxis("right").setWidth(85)
        self.getAxis("right").setScale(1_000_000)
        self.getAxis("bottom").setTicks([list(enumerate(("A vis.", "A total", "B vis.", "B total")))])
        self.getAxis("bottom").setStyle(tickLength=0)
        self.setMouseEnabled(x=False, y=False)
        self.setMenuEnabled(False)
        self.hideButtons()
        self.showGrid(y=True, alpha=0.18)
        self.setXRange(-0.5, 3.5, padding=0)
        brushes = []
        for color in colors:
            visible = QColor(color)
            visible.setAlpha(135)
            brushes.extend((visible, QColor(color)))
        self.bars = pg.BarGraphItem(x=np.arange(4), height=np.zeros(4), width=0.68,
                                    brushes=brushes, pen=None)
        self.addItem(self.bars)

    def update_bars(self, rates, peak):
        self.bars.setOpts(height=[rate if rate is not None else 0 for rate in rates])
        peak = max(peak, *(rate or 0 for rate in rates))
        self.setYRange(0, peak * 1.08 if peak else 0.001, padding=0)
        details = []
        for index, (visible, overall) in enumerate(zip(rates[::2], rates[1::2], strict=True)):
            for label, rate in (("visible", visible), ("total", overall)):
                value = pg.siFormat(rate * 1_000_000, suffix="bps") if rate is not None else "—"
                details.append(f"{CAMERAS[index]} {label}  {value}")
        self.setToolTip("\n".join(details) + "\nTotal is averaged over active capture time.")


class ComparisonGraph(QSplitter):
    following_changed = Signal(bool)
    visible_bitrates_updated = Signal(tuple)

    def __init__(self):
        super().__init__(Qt.Orientation.Vertical)
        self.setChildrenCollapsible(False)
        self.video = pg.PlotWidget(axisItems={"left": FrameSizeAxis("left")})
        self.following_live = True
        self.scrolling_live = False
        self.plot_origin = None
        self.elapsed = 0
        self.measurements = []
        self.use_dark = QApplication.palette().window().color().lightness() < 128
        background = "#171a1f" if self.use_dark else "#ffffff"
        self.video.setBackground(background)
        self.video.setMinimumHeight(165)
        plot = self.video.getPlotItem()
        plot.setLabel("left", "Video · frame size (√ scale)", units="KiB")
        self.tracks = {}
        for kind in ("metadata", "audio"):
            track = pg.PlotWidget(background=background)
            track.setMinimumHeight(95)
            track.setLabel("left", kind.title(), units="KiB")
            track.getAxis("left").enableAutoSIPrefix(False)
            track.showGrid(x=True, y=True, alpha=0.18)
            track.setMouseEnabled(x=True, y=False)
            track.setMenuEnabled(False)
            track.hideButtons()
            track.setXLink(plot)
            box = track.getViewBox()
            box.setLimits(minXRange=0.5, maxXRange=HISTORY_SECONDS)
            box.sigRangeChangedManually.connect(
                lambda axes, box=box: self.navigate_track(box, axes))
            self.tracks[kind] = track
        self.rows = {}
        self.bitrate_bars = {}
        colors = [variants[0 if self.use_dark else 1] for variants in COLORS]
        for kind, widget in (("video", self.video), *self.tracks.items()):
            row = QWidget()
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(4)
            meter = BitrateBars(background, colors)
            layout.addWidget(widget, 1)
            layout.addWidget(meter)
            self.addWidget(row)
            self.rows[kind] = row
            self.bitrate_bars[kind] = meter
            widget.getAxis("left").setWidth(82)
            widget.getAxis("left").enableAutoSIPrefix(False)
            widget.setLabel("bottom", "Elapsed time", units="s")
            widget.getAxis("bottom").enableAutoSIPrefix(False)
            for axis in (widget.getAxis("left"), widget.getAxis("bottom"),
                         meter.getAxis("right"), meter.getAxis("bottom")):
                axis.setTextPen("#d0d7e0" if self.use_dark else "#334151")
                axis.setPen("#818d9a")
        self.setSizes([360, 125, 125])
        plot.showGrid(x=True, y=True, alpha=0.18)
        plot.setMouseEnabled(x=True, y=False)
        plot.vb.setMouseMode(pg.ViewBox.PanMode)
        plot.vb.setLimits(minXRange=0.5, maxXRange=HISTORY_SECONDS)
        plot.setMenuEnabled(False)
        plot.hideButtons()

        self.bitrate = pg.ViewBox(enableMouse=False, enableMenu=False)
        self.bitrate.setEnabled(False)  # Let the main view receive drag and wheel events.
        plot.scene().addItem(self.bitrate)
        self.bitrate.setYLink(self.bitrate_bars["video"].getViewBox())
        self.bitrate.setXLink(plot)
        plot.vb.sigResized.connect(self.align_axes)
        self.align_axes()
        self.frame_series = []
        self.frame_extrema = []
        self.packet_series = {kind: [] for kind in self.tracks}
        self.rate_series = []

        self.legend = plot.addLegend(offset=(12, 12),
                                     labelTextColor="#dce3ec" if self.use_dark else "#253548")
        for name, variants in zip(CAMERAS, COLORS, strict=True):
            color = variants[0 if self.use_dark else 1]
            frame_pen = QColor(color)
            frame_pen.setAlpha(130)
            impulses = pg.PlotCurveItem(pen=pg.mkPen(frame_pen), connect="pairs",
                                        name=f"{name} frame size")
            extrema = pg.ScatterPlotItem(size=3, pen=None, brush=pg.mkBrush(color))
            for kind, track in self.tracks.items():
                bars = pg.BarGraphItem(x=[], height=[], width=0, pen=None, brush=frame_pen)
                track.addItem(bars)
                self.packet_series[kind].append(bars)
            rate = pg.PlotCurveItem(pen=pg.mkPen(color, width=2), connect="finite",
                                    name=f"{name} bitrate")
            # Live scrolling translates these curves between data refreshes.
            impulses.setCacheMode(QGraphicsItem.CacheMode.DeviceCoordinateCache)
            rate.setCacheMode(QGraphicsItem.CacheMode.DeviceCoordinateCache)
            plot.addItem(impulses)
            plot.addItem(extrema)
            self.bitrate.addItem(rate)
            self.legend.addItem(rate, rate.name())
            self.frame_series.append(impulses)
            self.frame_extrema.append(extrema)
            self.rate_series.append(rate)
        self.draw_timer = QTimer(self, interval=0, singleShot=True)
        self.draw_timer.timeout.connect(self.draw_visible)
        plot.vb.sigRangeChangedManually.connect(self.pause_following)
        plot.vb.sigXRangeChanged.connect(self.schedule_range_draw)
        plot.vb.sigResized.connect(self.schedule_draw)
        self.update_plot(None, None, [])

    def navigate_track(self, box, axes):
        if axes[0]:
            self.set_following(False)
            self.video.setXRange(*box.viewRange()[0], padding=0)

    def set_track(self, kind, index, enabled):
        self.packet_series[kind][index].setVisible(enabled)
        bottom = self.video
        for key, track in self.tracks.items():
            visible = any(item.isVisible() for item in self.packet_series[key])
            self.rows[key].setVisible(visible)
            if visible:
                bottom = track
        for kind, widget in (("video", self.video), *self.tracks.items()):
            axis = widget.getAxis("bottom")
            axis.setStyle(showValues=widget is bottom)
            axis.showLabel(widget is bottom)
            height = 40 if widget is bottom else 20
            axis.setHeight(height)
            self.bitrate_bars[kind].getAxis("bottom").setHeight(height)
        self.schedule_draw()

    def align_axes(self):
        view = self.video.getPlotItem().vb
        self.bitrate.setGeometry(view.sceneBoundingRect())
        self.bitrate.linkedViewChanged(view, pg.ViewBox.XAxis)

    def update_plot(self, origin, now, measurements, *, active=False):
        new_session = origin != self.plot_origin
        self.plot_origin = origin
        self.elapsed = max(0, now - origin) if origin is not None else 0
        self.measurements = measurements
        # Leave room to move the live edge before the next data refresh.
        latest = self.elapsed + BITRATE_SAMPLE_SECONDS if active else self.elapsed
        for widget in (self.video, *self.tracks.values()):
            widget.getViewBox().setLimits(xMin=max(0, self.elapsed - HISTORY_SECONDS),
                                          xMax=max(DISPLAY_SECONDS, latest))
        if new_session:
            self.set_following(True)
        if self.following_live:
            self.show_live_range(self.elapsed)
        self.draw_visible()

    def schedule_range_draw(self):
        if not self.scrolling_live:
            self.schedule_draw()

    def schedule_draw(self):
        self.draw_timer.start()

    def set_following(self, following):
        if following != self.following_live:
            self.following_live = following
            self.following_changed.emit(following)

    def pause_following(self, axes):
        if axes[0]:
            self.set_following(False)

    def back_to_live(self):
        self.set_following(True)
        self.show_live_range(self.elapsed)
        self.draw_visible()

    def scroll_live(self, now):
        if not self.following_live or self.plot_origin is None:
            return
        elapsed = now - self.plot_origin
        if elapsed <= DISPLAY_SECONDS:
            return
        self.scrolling_live = True
        try:
            # The linked axes still receive the range change and move existing curves.
            self.show_live_range(elapsed)
        finally:
            self.scrolling_live = False

    def show_live_range(self, elapsed):
        right = max(DISPLAY_SECONDS, elapsed)
        self.video.setXRange(right - DISPLAY_SECONDS, right, padding=0)

    @staticmethod
    def points_between(history, left, right, *, neighbors=False):
        first = bisect_left(history, left, key=itemgetter(0))
        last = bisect_right(history, right, key=itemgetter(0))
        if neighbors:
            first, last = max(0, first - 1), min(len(history), last + 1)
        return np.asarray(list(islice(history, first, last))).reshape(-1, 2).T

    @staticmethod
    def average_visible_bitrate(times, rates, left, right):
        """Average the visible line segments by duration, excluding gaps."""
        finite = np.isfinite(rates)
        starts = np.maximum(times[:-1], left)
        ends = np.minimum(times[1:], right)
        visible = finite[:-1] & finite[1:] & (ends > starts)
        if visible.any():
            widths = ends[visible] - starts[visible]
            offsets = starts[visible] - times[:-1][visible] + widths / 2
            start_rates = rates[:-1][visible]
            end_rates = rates[1:][visible]
            # A linear segment's mean is its value at the clipped midpoint.
            fractions = offsets / np.diff(times)[visible]
            midpoint_rates = start_rates + (end_rates - start_rates) * fractions
            return float(np.average(midpoint_rates, weights=widths))

        visible_rates = rates[finite & (times >= left) & (times <= right)]
        return float(visible_rates.mean()) if visible_rates.size else None

    def draw_visible(self):
        self.draw_timer.stop()
        view = self.video.getPlotItem().vb
        left, right = view.viewRange()[0]
        columns = max(1, int(view.width()))
        origin = self.plot_origin or 0
        start, end = origin + left, origin + right
        max_frame = max_rate = 0
        peaks = dict.fromkeys(self.tracks, 0)
        bar_rates = {kind: [None] * (2 * len(CAMERAS)) for kind in self.bitrate_bars}
        for index, stats in enumerate(self.measurements):
            impulses, extrema = self.frame_series[index], self.frame_extrema[index]
            line = self.rate_series[index]
            times, sizes = self.points_between(stats.frames, start, end)
            times = times - origin
            if sizes.size:
                max_frame = max(max_frame, float(sizes.max()))
                if not self.following_live and right - left > DISPLAY_SECONDS and sizes.size > columns:
                    # Mark the extremes without filling the zoomed-out chart with impulses.
                    pixels = np.minimum(((times - left) / (right - left) * columns).astype(int),
                                        columns - 1)
                    starts = np.r_[0, np.flatnonzero(np.diff(pixels)) + 1]
                    lows = np.minimum.reduceat(sizes, starts)
                    sizes = np.maximum.reduceat(sizes, starts)
                    times = left + (pixels[starts] + 0.5) * (right - left) / columns
                    distinct = lows < sizes
                    extrema.setData(np.r_[times, times[distinct]], np.sqrt(np.r_[sizes, lows[distinct]]))
                    impulses.setData([], [])
                else:
                    extrema.setData([], [])
                    heights = np.zeros(2 * len(sizes))
                    heights[1::2] = np.sqrt(sizes)
                    impulses.setData(np.repeat(times, 2), heights)
            else:
                impulses.setData([], [])
                extrema.setData([], [])
            for kind, packets in (("metadata", stats.metadata_sizes), ("audio", stats.audio_sizes)):
                bars = self.packet_series[kind][index]
                if not bars.isVisible():
                    continue
                times, sizes = self.points_between(packets, start, end)
                times = times - origin
                column_width = (right - left) / columns
                if sizes.size:
                    peaks[kind] = max(peaks[kind], float(sizes.max()))
                    if sizes.size > columns:
                        pixels = np.minimum(((times - left) / column_width).astype(int), columns - 1)
                        starts = np.r_[0, np.flatnonzero(np.diff(pixels)) + 1]
                        sizes = np.maximum.reduceat(sizes, starts)
                        times = left + (pixels[starts] + 0.5) * column_width
                bars.setOpts(x=times, height=sizes, width=2 * column_width)
            for kind, history, received, available in (
                ("video", stats.rates, stats.received, True),
                ("metadata", stats.metadata_rates, stats.metadata_received,
                 stats.has_metadata and self.packet_series["metadata"][index].isVisible()),
                ("audio", stats.audio_rates, stats.audio_received,
                 stats.has_audio and self.packet_series["audio"][index].isVisible()),
            ):
                if not available:
                    continue
                times, rates = self.points_between(history, start, end, neighbors=True)
                visible = self.average_visible_bitrate(times, rates, start, end)
                overall = received * 8 / (stats.active_seconds * 1_000_000) if stats.active_seconds else None
                bar_rates[kind][2 * index:2 * index + 2] = [visible, overall]
                if kind == "video":
                    line.setData(times - origin, rates)
                    valid_rates = rates[np.isfinite(rates)]
                    if valid_rates.size:
                        max_rate = max(max_rate, float(valid_rates.max()))
        for kind, peak in peaks.items():
            self.tracks[kind].setYRange(0, peak * 1.08 or 1, padding=0)
        self.video.setYRange(0, np.sqrt(max_frame) * 1.06 or 1, padding=0)
        for kind, meter in self.bitrate_bars.items():
            meter.update_bars(bar_rates[kind], max_rate if kind == "video" else 0)
        self.visible_bitrates_updated.emit(tuple(bar_rates["video"][::2]))


class CameraPanel(QGroupBox):
    def __init__(self, window, slot, name, camera, color):
        super().__init__(name)
        self.window = window
        self.camera = camera
        self.name = name
        self.preview = None
        self.metadata_view = None
        self.settings_key = f"cameras/{slot}"
        self.unsaved_login = None
        self.capture_address = None
        self.url_dropdown = QComboBox()
        self.url_dropdown.setEditable(True)
        self.url_dropdown.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.url_dropdown.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.url_dropdown.setAccessibleName("RTSP URL")
        self.url_dropdown.lineEdit().setPlaceholderText("rtsp://camera/stream")
        self.fields = {
            "url": self.url_dropdown.lineEdit(),
            "username": QLineEdit(),
            "password": QLineEdit(echoMode=QLineEdit.EchoMode.Password),
        }
        for key in ("url", "username"):
            self.fields[key].setText(window.settings.value(f"{self.settings_key}/{key}", "", type=str))
        self.update_url_dropdown(window.url_history)
        self.url_dropdown.activated.connect(self.select_saved_url)
        form = QFormLayout()
        for label, field_name in (("RTSP URL", "url"), ("Username", "username"), ("Password", "password")):
            form.addRow(label, self.url_dropdown if field_name == "url" else self.fields[field_name])
            self.fields[field_name].textEdited.connect(self.clear_error)
        self.remember_password = QCheckBox("Remember password")
        self.remember_password.setToolTip("Save the password in the OS credential store after connecting.")
        self.forget_password_button = QPushButton("Forget password")
        self.forget_password_button.setToolTip("Delete the saved password for this camera host and username.")
        self.forget_password_button.clicked.connect(self.forget_password)
        password_controls = QHBoxLayout()
        password_controls.addWidget(self.remember_password)
        password_controls.addWidget(self.forget_password_button)
        password_controls.addStretch()
        form.addRow("", password_controls)
        for field in ("url", "username"):
            self.fields[field].textEdited.connect(self.fields["password"].clear)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setStyleSheet(f"color: {color}; font-weight: bold;")
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.include_metadata = QCheckBox()
        self.include_metadata.setAccessibleName("Show metadata graph")
        self.metadata_button = QPushButton("Metadata ↗", flat=True)
        self.metadata_button.setAccessibleName("Open live metadata")
        self.metadata_button.setToolTip("Open the live metadata text stream.")
        self.metadata_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.metadata_button.clicked.connect(self.open_metadata)
        self.include_audio = QCheckBox("Audio")
        tracks = QHBoxLayout()
        for kind, checkbox in (("Metadata", self.include_metadata), ("Audio", self.include_audio)):
            checkbox.setChecked(window.settings.value(
                f"{self.settings_key}/include{kind}", True, type=bool))
            checkbox.setToolTip(f"Show and record {kind.lower()} packet sizes in KiB.")
        tracks.addWidget(self.include_metadata)
        tracks.addWidget(self.metadata_button)
        tracks.addWidget(self.include_audio)
        tracks.addStretch()
        controls = QHBoxLayout()
        self.start_button = QPushButton("Start")
        self.stop_button = QPushButton("Stop")
        self.restart_button = QPushButton("Restart")
        self.preview_button = QPushButton("Live View")
        for button, callback in ((self.start_button, self.start), (self.stop_button, self.stop),
                                 (self.restart_button, self.restart), (self.preview_button, self.open_preview)):
            button.clicked.connect(callback)
            controls.addWidget(button)
        controls.addStretch()

        self.field_error = QLabel()
        self.field_error.setWordWrap(True)
        self.field_error.hide()
        info = QVBoxLayout()
        info.addLayout(controls)
        info.addLayout(tracks)
        info.addWidget(self.status)
        info.addWidget(self.summary)
        row = QHBoxLayout()
        row.addLayout(info, 1)
        self.thumbnail = CameraThumbnail(self.camera)
        self.thumbnail.popout_requested.connect(self.open_preview)
        row.addWidget(self.thumbnail, alignment=Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.field_error)
        layout.addLayout(row)
        self.refresh()

    def clear_error(self):
        self.field_error.hide()
        for field in self.fields.values():
            field.setStyleSheet("")

    def select_saved_url(self):
        self.clear_error()
        settings = self.window.settings
        last_url = settings.value(f"{self.settings_key}/url", "", type=str)
        last_username = settings.value(f"{self.settings_key}/username", "", type=str)
        address = self.url_dropdown.currentText()
        username = last_username if address == last_url else ""
        if not username:
            try:
                service = credential_service(camera_url(address))
            except ConnectionInputError:
                pass
            else:
                username = self.window.saved_keyring_usernames.get(service, "")
        self.fields["username"].setText(username)
        self.fields["password"].clear()
        self.remember_password.setChecked(False)

    def update_url_dropdown(self, urls):
        current_text = self.url_dropdown.currentText()
        self.url_dropdown.clear()
        self.url_dropdown.addItems(urls)
        index = self.url_dropdown.findText(current_text)
        self.url_dropdown.setCurrentIndex(index)
        if index < 0:
            self.url_dropdown.setEditText(current_text)

    def start(self):
        self.clear_error()
        try:
            url = camera_url(self.fields["url"].text(), self.fields["username"].text(),
                             self.fields["password"].text())
        except ConnectionInputError as error:
            field = self.fields[error.field_name]
            field.setStyleSheet("QLineEdit { border: 1px solid #d34b4b; }")
            field.setFocus()
            self.field_error.setText(str(error))
            self.field_error.show()
            return
        service = credential_service(url)
        parts = urlsplit(url)
        if parts.username and parts.password is None:
            username = unquote(parts.username)
            try:
                password = system_keyring().get_password(service, username)
            except Exception:
                if self.window.saved_keyring_usernames.get(service) == username:
                    self.show_password_message("Couldn't open the OS credential store. Enter the camera password.")
                    return
            else:
                if password:
                    address = urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1]))
                    url = camera_url(address, username, password)
        now = monotonic()
        self.window.begin_graph_session(now)
        self.unsaved_login = remembered_login(url)
        self.capture_address = self.unsaved_login[0]
        self.thumbnail.clear()
        self.camera.start(url, now)
        self.refresh()
        self.refresh_summary(None)

    def show_password_message(self, message):
        self.field_error.setText(message)
        self.field_error.show()

    def save_password(self):
        url = self.camera.url
        parts = urlsplit(url)
        if not parts.username or not parts.password:
            return
        service = credential_service(url)
        username = unquote(parts.username)
        try:
            system_keyring().set_password(service, username, unquote(parts.password))
        except Exception:
            self.show_password_message("Couldn't save the password in the OS credential store.")
            return
        self.window.saved_keyring_usernames[service] = username
        self.window.settings.setValue("cameras/keyringUsernames", self.window.saved_keyring_usernames)

    def forget_password(self):
        self.clear_error()
        try:
            url = camera_url(self.fields["url"].text(), self.fields["username"].text())
        except ConnectionInputError as error:
            self.show_password_message(str(error))
            return
        service = credential_service(url)
        username = remembered_login(url)[1] or self.window.saved_keyring_usernames.get(service)
        if not username:
            self.show_password_message("Enter the username whose saved password you want to forget.")
            return
        try:
            system_keyring().delete_password(service, username)
        except Exception:
            self.show_password_message(
                "Couldn't delete the password. Check whether the OS credential store is unlocked "
                "and has an entry for this username.")
            return
        if self.window.saved_keyring_usernames.get(service) == username:
            self.window.saved_keyring_usernames.pop(service)
            self.window.settings.setValue("cameras/keyringUsernames", self.window.saved_keyring_usernames)
        self.fields["password"].clear()
        self.remember_password.setChecked(False)
        self.window.statusBar().showMessage("Saved camera password removed.", 5000)

    def stop(self):
        if self.preview is not None:
            self.preview.close()
        self.camera.stop()
        self.unsaved_login = None
        self.refresh()

    def restart(self):
        self.camera.restart()
        self.refresh()

    def open_preview(self):
        if self.preview is None:
            self.preview = LiveView(self.name, self.camera, self.window)
            self.preview.destroyed.connect(self.preview_closed)
        self.preview.show()
        self.preview.raise_()
        self.preview.activateWindow()

    def preview_closed(self):
        self.preview = None

    def open_metadata(self):
        if self.metadata_view is None:
            self.metadata_view = MetadataView(self.name, self.camera, self.window)
            self.metadata_view.destroyed.connect(self.metadata_closed)
            self.camera.set_metadata_view(True)
        self.metadata_view.show()
        self.metadata_view.raise_()
        self.metadata_view.activateWindow()

    def metadata_closed(self):
        self.metadata_view = None
        self.camera.set_metadata_view(False)

    def refresh(self):
        if self.metadata_view is not None:
            self.metadata_view.refresh()
        if self.unsaved_login is not None and self.camera.measurements.frame_count:
            url, username = self.unsaved_login
            self.unsaved_login = None
            settings = self.window.settings
            settings.setValue(f"{self.settings_key}/url", url)
            settings.setValue(f"{self.settings_key}/username", username)
            self.window.remember_url(url)
            if self.remember_password.isChecked():
                self.save_password()
            settings.sync()
            if settings.status() != QSettings.Status.NoError:
                self.field_error.setText("Couldn't save the last connection settings.")
                self.field_error.show()
        busy = self.camera.enabled or self.camera.attempt is not None
        self.url_dropdown.setDisabled(busy)
        self.remember_password.setDisabled(busy)
        self.forget_password_button.setDisabled(busy)
        for field in self.fields.values():
            field.setReadOnly(busy)
        self.start_button.setEnabled(not busy)
        self.stop_button.setEnabled(self.camera.enabled)
        self.restart_button.setEnabled(self.camera.enabled and self.camera.action != "restart")
        self.preview_button.setEnabled(self.camera.enabled)
        self.thumbnail.refresh()
        status = self.camera.status
        if status == "Live" and self.camera.codec:
            codec = self.camera.codec
            status = f"Live · {CODEC_LABELS.get(codec, codec.upper())}"
            if self.camera.resolution is not None:
                width, height = self.camera.resolution
                status += f" · {width} × {height}"
        if self.status.text() != status:
            self.status.setText(status)

    def refresh_summary(self, average_bitrate):
        stats = self.camera.measurements
        field = self.window.recording_days
        days = int(field.text()) if field.hasAcceptableInput() else None
        bitrate = "—"
        if average_bitrate is not None:
            bitrate = f"{average_bitrate:.3f} Mb/s"
            bitrate += recording_estimate(average_bitrate, days)
        elif self.camera.status == "Live" and stats.rate is None:
            bitrate = "Buffering…"
        fps = f"{stats.frame_count / stats.active_seconds:.2f}" if stats.active_seconds >= 1 else "—"
        megabytes = stats.received / 1_000_000
        overall = "—"
        if stats.active_seconds > 0:
            overall_bitrate = megabytes * 8 / stats.active_seconds
            overall = f"{overall_bitrate:.3f} Mb/s"
            overall += recording_estimate(overall_bitrate, days)
        summary = (
            f"Avg visible bitrate  {bitrate}  ·  Avg FPS  {fps}\n"
            f"Frames  {stats.frame_count:,}  ·  I-frames  {stats.intra_count:,}\n"
            f"Overall bitrate  {overall}\n"
            f"MBs received  {megabytes:,.3f}"
        )
        if stats.unknown_sizes:
            summary += f"\nFrame sizes unavailable for {stats.unknown_sizes:,} frames"
        if self.include_metadata.isChecked() and stats.has_metadata:
            metadata_mb = stats.metadata_received / 1_000_000
            summary += (f"\nMetadata  {metadata_mb:,.3f} MB"
                        f"  ·  Video + metadata  {megabytes + metadata_mb:,.3f} MB")
        elif self.include_metadata.isChecked() and stats.frame_count:
            summary += "\nNo metadata track detected"
        if self.include_audio.isChecked():
            if stats.has_audio:
                summary += f"\nAudio  {stats.audio_received / 1_000_000:,.3f} MB"
            elif stats.frame_count:
                summary += "\nNo audio track detected"
        self.summary.setText(summary)

    def snapshot_details(self):
        url = self.capture_address
        if url is None:
            try:
                url, _ = remembered_login(camera_url(self.fields["url"].text()))
            except ConnectionInputError:
                url = ""
        return self.name, self.status.text(), url, self.summary.text()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("RTSP Frame Graph")
        self.resize(1100, 900)
        self.origin = None
        self.graph_session = 0
        self.next_plot = 0
        self.graph_running = False
        self.closing = False
        self.recording = None
        self.settings = QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                                  "rtsp-frame-graph", parent=self)
        self.saved_keyring_usernames = self.settings.value("cameras/keyringUsernames", {})
        self.url_history = self.settings.value("cameras/urlHistory", [], type=list)
        if not self.settings.contains("cameras/urlHistory"):
            legacy_urls = []
            for slot in ("a", "b"):
                legacy_urls.append(self.settings.value(f"cameras/{slot}/url", "", type=str))
                legacy_urls.extend(self.settings.value(f"cameras/{slot}/urlHistory", [], type=list))
            self.url_history = list(dict.fromkeys(url for url in legacy_urls if url))
            self.settings.setValue("cameras/urlHistory", self.url_history)
        self.recording_days = QLineEdit()
        self.recording_days.setValidator(QRegularExpressionValidator(
            QRegularExpression("[1-9][0-9]{0,3}"), self.recording_days))
        self.recording_days.setFixedWidth(self.recording_days.fontMetrics().horizontalAdvance("9999") + 20)
        saved_days = self.settings.value("graph/recordingDays", 30, type=int)
        self.recording_days.setText(str(saved_days if 1 <= saved_days <= 9999 else 30))
        self.recording_days.setToolTip(
            "Enter 1–9999 days to estimate storage in decimal GB for continuous video recording.")
        self.cameras = [Camera(), Camera()]
        self.graph = ComparisonGraph()
        self.panels = [
            CameraPanel(self, slot, name, camera, colors[0 if self.graph.use_dark else 1])
            for slot, name, camera, colors in zip(("a", "b"), CAMERAS, self.cameras, COLORS, strict=True)
        ]
        self.graph.visible_bitrates_updated.connect(self.refresh_summaries)
        for index, panel in enumerate(self.panels):
            for kind, checkbox in (("metadata", panel.include_metadata), ("audio", panel.include_audio)):
                self.graph.set_track(kind, index, checkbox.isChecked())
                checkbox.toggled.connect(
                    lambda enabled, index=index, kind=kind: self.set_track(kind, index, enabled))
        self.graph.update_plot(None, None, [camera.measurements for camera in self.cameras])
        controls = QHBoxLayout()
        for panel in self.panels:
            controls.addWidget(panel, 1)
        group_layout = QVBoxLayout()
        self.group_buttons = {}
        for title, control in (("Start Both", "start_button"), ("Stop Both", "stop_button"),
                               ("Restart Both", "restart_button"), ("Live View Both", "preview_button")):
            button = QPushButton(title)
            targets = [(panel.fields["url"], getattr(panel, control)) for panel in self.panels]
            self.group_buttons[button] = targets
            button.clicked.connect(lambda checked, targets=targets: self.run_group_action(targets))
            group_layout.addWidget(button)
        group_layout.addStretch()
        controls.addLayout(group_layout)
        exports = QHBoxLayout()
        self.live_button = QPushButton("Back to Live")
        self.live_button.setEnabled(False)
        self.live_button.setToolTip("Show the latest 60 seconds. Drag the graph to pan or scroll to zoom.")
        self.live_button.clicked.connect(self.graph.back_to_live)
        self.graph.following_changed.connect(lambda following: self.live_button.setEnabled(not following))
        exports.addWidget(self.live_button)
        self.bitrate_period = QComboBox()
        self.bitrate_period.addItem("Auto (GOV period)", None)
        for seconds in range(1, MAX_MANUAL_BITRATE_PERIOD + 1):
            self.bitrate_period.addItem(f"{seconds} s", seconds)
        saved_period = self.settings.value("graph/bitratePeriod", str(DEFAULT_BITRATE_PERIOD), type=str)
        period_index = (0 if saved_period == "auto"
                        else self.bitrate_period.findText(f"{saved_period} s"))
        if period_index < 0:
            period_index = self.bitrate_period.findData(DEFAULT_BITRATE_PERIOD)
        self.bitrate_period.setCurrentIndex(period_index)
        self.bitrate_period.currentIndexChanged.connect(self.save_bitrate_period)
        bitrate_label = QLabel("Bitrate averaging")
        bitrate_label.setBuddy(self.bitrate_period)
        self.bitrate_period.setAccessibleName(bitrate_label.text())
        self.bitrate_period.setToolTip(
            "Set the full smoothing window for new bitrate points. Auto follows each camera’s "
            "interval between I-frames and uses 5 s until a period is measured.")
        exports.addWidget(bitrate_label)
        exports.addWidget(self.bitrate_period)
        days_label = QLabel("Recording days")
        days_label.setBuddy(self.recording_days)
        self.recording_days.setAccessibleName(days_label.text())
        self.recording_days.textChanged.connect(self.update_recording_days)
        exports.addWidget(days_label)
        exports.addWidget(self.recording_days)
        exports.addStretch()
        self.record_button = QPushButton("Start Recording…")
        self.record_button.clicked.connect(self.toggle_recording)
        self.snapshot_button = QPushButton("Save Snapshot…")
        self.snapshot_button.clicked.connect(self.save_snapshot)
        exports.addWidget(self.record_button)
        exports.addWidget(self.snapshot_button)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.addLayout(controls)
        layout.addLayout(exports)
        layout.addWidget(self.graph, 1)
        self.setCentralWidget(content)

        self.timer = QTimer(self, interval=50)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.tick()

    def begin_graph_session(self, now):
        if any(camera.enabled for camera in self.cameras):
            return
        self.origin = now
        self.graph_session += 1
        self.next_plot = 0
        measurements = [camera.measurements for camera in self.cameras]
        for stats in measurements:
            for history in (stats.frames, stats.metadata_sizes, stats.audio_sizes, *stats.rate_histories):
                history.clear()
        self.graph.update_plot(now, now, measurements)

    def export_path(self, title, label, suffix):
        directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        if not directory or not Path(directory).is_dir():
            directory = str(Path.home())
        dialog = QFileDialog(self, title, directory, label)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setDefaultSuffix(suffix)
        date = datetime.now().strftime("%Y%m%d-%H%M%S")
        dialog.selectFile(f"rtsp-graph-{date}.{suffix}")
        if dialog.exec():
            return Path(dialog.selectedFiles()[0])
        return None

    def toggle_recording(self):
        if self.recording is not None:
            self.stop_recording()
            return
        path = self.export_path("Record graph data", "CSV files (*.csv)", "csv")
        if path is None:
            return
        try:
            self.recording = GraphRecording(path)
        except OSError as error:
            self.statusBar().showMessage(f"Could not start recording: {error}", 8000)
            return
        self.record_button.setText("Stop Recording")
        self.statusBar().showMessage(f"Recording graph data to {path.name}")

    def stop_recording(self, error=None):
        recording, self.recording = self.recording, None
        if recording is None:
            return
        self.record_button.setText("Start Recording…")
        try:
            recording.file.close()
        except OSError as close_error:
            error = error or close_error
        message = f"Graph recording stopped: {error}" if error else "Graph recording saved."
        self.statusBar().showMessage(message, 8000)

    def record_point(self, camera, when, *, frame_size=None, bitrate=None,
                     metadata_size=None, combined_bitrate=None, audio_size=None):
        recording = self.recording
        if recording is None or self.origin is None or when < max(self.origin, recording.started):
            return
        try:
            recording.write(self.graph_session, camera, when - self.origin, frame_size, bitrate,
                            metadata_size, combined_bitrate, audio_size)
        except OSError as error:
            self.stop_recording(error)

    def save_snapshot(self):
        path = self.export_path("Save graph snapshot", "PNG images (*.png)", "png")
        if path is None:
            return
        self.graph.draw_visible()
        try:
            save_graph_snapshot(path, self.graph, [panel.snapshot_details() for panel in self.panels])
        except OSError as error:
            self.statusBar().showMessage(f"Could not save snapshot: {error}", 8000)
        else:
            self.statusBar().showMessage(f"Snapshot saved to {path.name}", 8000)

    @staticmethod
    def available_group_targets(targets):
        return [button for url, button in targets if url.text().strip() and button.isEnabled()]

    def remember_url(self, url):
        if self.url_history and self.url_history[0] == url:
            return
        if url in self.url_history:
            self.url_history.remove(url)
        self.url_history.insert(0, url)
        self.settings.setValue("cameras/urlHistory", self.url_history)
        for panel in self.panels:
            panel.update_url_dropdown(self.url_history)

    def run_group_action(self, targets):
        for button in self.available_group_targets(targets):
            button.click()

    def refresh_summaries(self, average_bitrates):
        for panel, average_bitrate in zip(self.panels, average_bitrates, strict=True):
            panel.refresh_summary(average_bitrate)

    def save_bitrate_period(self):
        period = self.bitrate_period.currentData()
        self.settings.setValue("graph/bitratePeriod", "auto" if period is None else period)

    def update_recording_days(self, text):
        if self.recording_days.hasAcceptableInput():
            self.settings.setValue("graph/recordingDays", int(text))
        self.graph.draw_visible()

    def set_track(self, kind, index, enabled):
        panel = self.panels[index]
        self.settings.setValue(f"{panel.settings_key}/include{kind.title()}", enabled)
        self.graph.set_track(kind, index, enabled)

    def handle_metadata(self, panel, packet):
        if panel.metadata_view is not None:
            panel.metadata_view.append_packet(packet)
        if self.recording is not None and panel.include_metadata.isChecked():
            self.record_point(panel.name, packet.when, metadata_size=packet.size / 1024)

    def tick(self):
        now = monotonic()
        for panel in self.panels:
            on_frame = on_metadata = on_audio = None
            if self.recording is not None:
                on_frame = lambda frame, camera=panel.name: self.record_point(
                    camera, frame.when, frame_size=frame.size / 1024)
                if panel.include_audio.isChecked():
                    on_audio = lambda packet, camera=panel.name: self.record_point(
                        camera, packet.when, audio_size=packet.size / 1024)
            if panel.metadata_view is not None or (self.recording is not None and panel.include_metadata.isChecked()):
                on_metadata = lambda packet, panel=panel: self.handle_metadata(panel, packet)
            panel.camera.tick(now, on_frame, on_metadata, on_audio)
            panel.refresh()
        for button, targets in self.group_buttons.items():
            button.setEnabled(bool(self.available_group_targets(targets)))
        if self.closing and all(camera.attempt is None for camera in self.cameras):
            self.close()
            return
        active = any(camera.enabled for camera in self.cameras)
        if now >= self.next_plot or (self.graph_running and not active):
            if active or self.graph_running:
                measurements = [camera.measurements for camera in self.cameras]
                period = self.bitrate_period.currentData()
                for panel, stats in zip(self.panels, measurements, strict=True):
                    for timestamp, rate, combined in stats.sample(now, period):
                        self.record_point(panel.name, timestamp, bitrate=rate,
                                          combined_bitrate=combined if panel.include_metadata.isChecked()
                                          else None)
                self.graph.update_plot(self.origin, now, measurements, active=active)
            if self.recording is not None:
                try:
                    self.recording.file.flush()
                except OSError as error:
                    self.stop_recording(error)
            self.next_plot = now + BITRATE_SAMPLE_SECONDS
        elif active and self.isVisible() and not self.isMinimized():
            self.graph.scroll_live(now)
        self.graph_running = active

    def closeEvent(self, event):
        if not self.closing:
            self.closing = True
            self.centralWidget().setEnabled(False)
            self.stop_recording()
            for panel in self.panels:
                if panel.metadata_view is not None:
                    panel.metadata_view.close()
                panel.stop()
                panel.thumbnail.close_converter()
        if any(camera.attempt is not None for camera in self.cameras):
            event.ignore()
        else:
            self.timer.stop()
            super().closeEvent(event)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", metavar="RTSP_URL", nargs="?", help="start Camera A with this RTSP URL")
    args = parser.parse_args()
    if sys.version_info < (3, 12) and pyside_version == "6.12.0":
        parser.exit(1, "PySide6 6.12.0 can crash on Python 3.10 and 3.11. "
                       "Install the project's requirements in a fresh virtual environment.\n")
    if args.url is not None:
        try:
            camera_url(args.url)
        except ConnectionInputError as error:
            parser.error(str(error))

    # Player diagnostics use fixed descriptions since FFmpeg logs can echo a URL.
    if av is not None:
        av.logging.set_level(av.logging.PANIC)
    app = QApplication([sys.argv[0]])
    app.setDesktopFileName("rtsp-frame-graph")
    window = MainWindow()
    signal.signal(signal.SIGINT, lambda *_: window.close())
    window.show()
    if args.url is not None:
        panel = window.panels[0]
        panel.fields["url"].setText(args.url)
        panel.fields["username"].clear()
        panel.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
