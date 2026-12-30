"""Plot a metric against replay positions using display data supplied by the panel."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from html import escape
from math import floor

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget


from source.gui.ui_style import typography
class PlotMark(Enum):
    VALUE = auto()
    LOWER = auto()
    UPPER = auto()
    MATE_BLACK = auto()
    MATE_WHITE = auto()
    MATE_UNKNOWN = auto()
    MISSING = auto()
    PENDING = auto()
    FAILED = auto()
    EXCLUDED = auto()
    WDL_MISSING = auto()
    UNAVAILABLE = auto()
    DECISIVE = auto()
    EXPERIMENTAL = auto()


@dataclass(frozen=True, slots=True)
class PlotPoint:
    mark: PlotMark
    label: str
    value: int | None = None
    bounded: bool = False
    source: tuple | None = None


@dataclass(frozen=True, slots=True)
class TimelineSeries:
    title: str
    axis_label: str
    last_ply: int
    placement_boundary: int | None
    point_at: Callable[[int], PlotPoint]
    win_rate: bool = False
    revision: Callable[[], int] | None = None


_SYMBOLS = {PlotMark.MISSING: "○", PlotMark.PENDING: "·", PlotMark.FAILED: "×", PlotMark.EXCLUDED: "□",
            PlotMark.WDL_MISSING: "○", PlotMark.UNAVAILABLE: "／"}
_MATES = (PlotMark.MATE_BLACK, PlotMark.MATE_WHITE, PlotMark.MATE_UNKNOWN)


class RecordAnalysisGraph(QWidget):
    seek_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("棋譜解析の評価値グラフ")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        typography(self, 13)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.series: TimelineSeries | None = None
        self.selected: int | None = None
        self.fixed_limit: int | None = None
        self._pixmap: QPixmap | None = None
        self._render_key: tuple | None = None
        self._limit = 1000

    def set_series(self, series: TimelineSeries | None, selected: int) -> None:
        if self._render_key is not None and self._render_key[0] is not series:
            self._pixmap = self._render_key = None
        self.series = series
        self.selected = selected
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(500, 162)

    def minimumSizeHint(self) -> QSize:
        return QSize(190, 107)

    def _axis(self) -> QRectF:
        height = self.fontMetrics().height()
        left = max(48, self.fontMetrics().horizontalAdvance("−99,999") + 8)
        return QRectF(left, height * 2 + 4, self.width() - left - 16, self.height() - height * 4 - 8)

    def _x(self, axis: QRectF, ply: int) -> float:
        return axis.left() + axis.width() * (ply + 0.5) / (self.series.last_ply + 1)

    def ply_at(self, point: QPointF) -> int | None:
        axis = self._axis()
        if (self.series is None or axis.width() <= 0 or axis.height() <= 0 or
                not axis.adjusted(0, -self.fontMetrics().height(), 0, self.fontMetrics().height()).contains(point)):
            return None
        offset = floor((point.x() - axis.left()) * (self.series.last_ply + 1) / axis.width())
        return min(self.series.last_ply, max(0, offset))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        series = self.series
        if series is None:
            self._pixmap = self._render_key = None
            painter.fillRect(self.rect(), self.palette().color(QPalette.ColorRole.Base))
            painter.setPen(self.palette().color(QPalette.ColorRole.Text))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "開始すると解析結果を表示します")
            return
        axis = self._axis()
        if axis.width() <= 0 or axis.height() <= 0:
            return

        ratio = self.devicePixelRatioF()
        width, height = round(self.width() * ratio), round(self.height() * ratio)
        key = (series, series.revision() if series.revision else None, self.fixed_limit,
               width, height, ratio, self.palette().cacheKey(), self.font().key())
        if width * height > 4_194_304:
            self._pixmap = self._render_key = None
            self._render(painter, axis)
        else:
            if self._pixmap is None or key != self._render_key:
                pixmap = QPixmap(width, height)
                pixmap.setDevicePixelRatio(ratio)
                with QPainter(pixmap) as target:
                    target.setFont(self.font())
                    self._render(target, axis)
                self._pixmap, self._render_key = pixmap, key
            painter.drawPixmap(0, 0, self._pixmap)

        ink = self.palette().color(QPalette.ColorRole.Text)
        painter.setPen(ink)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        height = painter.fontMetrics().height()
        title = series.title
        if self.selected is not None:
            title += f"　｜　選択 {self.selected}手"
            x = self._x(axis, self.selected)
            painter.setPen(QPen(ink, 1, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(x, axis.top()), QPointF(x, axis.bottom() + height))
            point = series.point_at(self.selected)
            if point.value is not None:
                location = self._location(axis, x, point.value, self._limit)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(ink, 1.6))
                painter.drawEllipse(location, 7, 7)
            painter.setPen(ink)
        painter.drawText(6, height, title)

    def _location(self, axis: QRectF, x: float, value: int, limit: int) -> QPointF:
        if self.series.win_rate:
            y = axis.bottom() - value / limit * axis.height()
        else:
            clipped = max(-limit, min(limit, value))
            y = axis.center().y() - clipped / limit * axis.height() / 2
        return QPointF(x, y)

    def _render(self, painter: QPainter, axis: QRectF) -> None:
        palette = self.palette()
        base = palette.color(QPalette.ColorRole.Base)
        ink = palette.color(QPalette.ColorRole.Text)
        guide = palette.color(QPalette.ColorRole.Mid)
        line = QColor("#76d8e5" if base.lightness() < 128 else "#006477")
        painter.fillRect(self.rect(), base)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        height = painter.fontMetrics().height()
        points = [self.series.point_at(ply) for ply in range(self.series.last_ply + 1)]
        if self.series.win_rate:
            limit = 1000
            ticks = ("100%", "50%", "0%")
        else:
            maximum = max((abs(point.value) for point in points if point.value is not None), default=0)
            step = 10 ** max(2, len(str(maximum)) - 2)
            limit = self.fixed_limit or max(step, ((maximum + step - 1) // step) * step)
            ticks = tuple(f"{value:,}" if abs(value) < 100_000 else f"{value:.1e}" for value in (limit, 0, -limit))
        self._limit = limit
        boundary = self.series.placement_boundary
        if boundary is not None:
            split = self._x(axis, boundary)
            shade = QColor(line)
            shade.setAlpha(24)
            painter.fillRect(QRectF(axis.left(), axis.top(), split - axis.left(), axis.height()), shade)
            painter.setPen(QPen(guide, 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(split, axis.top() - height), QPointF(split, axis.bottom()))
            painter.setPen(ink)
            label = "配置完了・対局0手"
            width = painter.fontMetrics().horizontalAdvance(label)
            left = max(axis.left(), min(split + 3, axis.right() - width))
            painter.drawText(QPointF(left, axis.top() - 4), label)

        painter.setPen(QPen(guide, 1))
        painter.drawRect(axis)
        painter.drawLine(QPointF(axis.left(), axis.center().y()), QPointF(axis.right(), axis.center().y()))
        align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        for label, y in zip(ticks, (axis.top(), axis.center().y(), axis.bottom())):
            painter.setPen(ink)
            painter.drawText(QRectF(0, y - height / 2, axis.left() - 4, height), align, label.replace("-", "−"))

        path = QPainterPath()
        previous = None
        markers = []
        for ply, point in enumerate(points):
            x = self._x(axis, ply)
            value = point.value
            if value is None:
                previous = None
                self._draw_non_numeric(painter, point, x, axis, height, line, ink)
                continue
            location = self._location(axis, x, value, limit)
            if point.mark in (PlotMark.VALUE, PlotMark.EXPERIMENTAL):
                if previous is not None and previous.source == point.source:
                    path.lineTo(location)
                else:
                    path.moveTo(location)
                previous = point
            else:
                previous = None
            markers.append((location, point, abs(value) > limit and not self.series.win_rate))

        painter.setPen(QPen(line, 1.6))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        for location, point, clipped in markers:
            self._draw_numeric(painter, location, point, clipped, line, base)

        painter.setPen(ink)
        bottom = self.height() - height - 1
        painter.drawText(QRectF(axis.left(), bottom, axis.width(), height), Qt.AlignmentFlag.AlignCenter,
                         self.series.axis_label)
        painter.drawText(QRectF(axis.left(), bottom, axis.width(), height), Qt.AlignmentFlag.AlignLeft, "0")
        if self.series.last_ply:
            painter.drawText(QRectF(axis.left(), bottom, axis.width(), height), Qt.AlignmentFlag.AlignRight,
                             str(self.series.last_ply))

    @staticmethod
    def _draw_non_numeric(painter, point, x, axis, height, line, ink) -> None:
        if point.mark in _MATES:
            y = {PlotMark.MATE_BLACK: axis.top() + 6, PlotMark.MATE_WHITE: axis.bottom() - 6,
                 PlotMark.MATE_UNKNOWN: axis.center().y()}[point.mark]
            painter.setPen(QPen(line, 1.3))
            painter.setBrush(Qt.BrushStyle.NoBrush if point.bounded else line)
            painter.drawPolygon(QPolygonF([QPointF(x, y - 4), QPointF(x + 4, y),
                                           QPointF(x, y + 4), QPointF(x - 4, y)]))
        else:
            painter.setPen(ink)
            painter.drawText(QRectF(x - 8, axis.bottom() + 1, 16, height), Qt.AlignmentFlag.AlignCenter,
                             _SYMBOLS[point.mark])

    @staticmethod
    def _draw_numeric(painter, location, point, clipped, line, base) -> None:
        x, y = location.x(), location.y()
        painter.setPen(QPen(line, 1.3))
        if point.mark in (PlotMark.LOWER, PlotMark.UPPER):
            direction = -1 if point.mark is PlotMark.LOWER else 1
            painter.setBrush(base)
            painter.drawPolygon(QPolygonF([QPointF(x, y + direction * 4), QPointF(x - 4, y - direction * 3),
                                           QPointF(x + 4, y - direction * 3)]))
        elif point.mark in (PlotMark.DECISIVE, PlotMark.EXPERIMENTAL):
            painter.setBrush(Qt.BrushStyle.NoBrush if point.mark is PlotMark.EXPERIMENTAL else line)
            painter.drawPolygon(QPolygonF([QPointF(x, y - 4), QPointF(x + 4, y),
                                           QPointF(x, y + 4), QPointF(x - 4, y)]))
        else:
            painter.setBrush(line)
            painter.drawEllipse(location, 2.1, 2.1)
        if clipped:
            inside = 1 if point.value > 0 else -1
            painter.drawPolyline(QPolygonF([QPointF(x - 5, y + inside * 9), QPointF(x, y + inside * 5),
                                            QPointF(x + 5, y + inside * 9)]))

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            ply = self.ply_at(QPointF(event.pos()))
            if ply is None:
                QToolTip.hideText()
            else:
                point = self.series.point_at(ply)
                label = point.label
                if (not self.series.win_rate and self.fixed_limit is not None
                        and point.value is not None and abs(point.value) > self.fixed_limit):
                    label += "\n表示範囲外"
                QToolTip.showText(event.globalPos(), escape(label).replace("\n", "<br>"), self)
            return True
        return super().event(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and (ply := self.ply_at(event.position())) is not None:
            self.seek_requested.emit(ply)
            event.accept()
        else:
            super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:
        if self.series is not None and self.selected is not None and event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            step = -1 if event.key() == Qt.Key.Key_Left else 1
            self.seek_requested.emit(max(0, min(self.series.last_ply, self.selected + step)))
            event.accept()
        else:
            super().keyPressEvent(event)
