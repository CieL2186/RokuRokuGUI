"""Plot the evaluations already recorded for committed AI moves."""

from dataclasses import dataclass
from html import escape
from math import log10
from collections import defaultdict

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QLabel, QSizePolicy, QToolTip, QVBoxLayout, QWidget

from source.controller.match_search_info import EvaluationHistory, EvaluationPoint
from source.engine.search_info import CentipawnScore, MateScore
from source.engine.usi_parser import ScoreBound
from source.gui.search_info_text import SIDE_NAMES, engine_name, score_text, target_text


@dataclass(frozen=True, slots=True)
class EvaluationGraphData:
    history: EvaluationHistory
    confirmed_plies: int
    placement_boundary: int | None
    ai_seats: tuple[str, ...]

    @property
    def first_ply(self) -> int:
        if self.confirmed_plies == 0:
            return 0
        return max(1, min(self.confirmed_plies, self.history.evicted_through_ply + 1))


def point_details(point: EvaluationPoint) -> str:
    context = point.context
    score = point.black_score
    kind = "詰み" if isinstance(score, MateScore) else "通常評価"
    bound = {ScoreBound.EXACT: "確定評価", ScoreBound.LOWER: "下限", ScoreBound.UPPER: "上限"}[score.bound]
    depth = str(point.depth) if point.depth is not None else "未取得"
    return (
        f"{target_text(context)}　{SIDE_NAMES[context.position.side_to_move]}AI　{engine_name(context.engine)}\n"
        f"{score_text(score)}　{kind}・{bound}　探索深さ {depth}\n"
        f"{context.confirmed_plies}手確定後の探索開始局面（選択手 {point.move.to_usi()}）"
    )


class EvaluationCanvas(QWidget):
    point_selected = Signal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAccessibleName("先手基準のAI評価値グラフ")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.data: EvaluationGraphData | None = None
        self._hits: list[tuple[QPointF, EvaluationPoint]] = []
        self._pixmap: QPixmap | None = None
        self._render_key: tuple | None = None

    def sizeHint(self) -> QSize:
        return QSize(210, 164)

    def set_data(self, data: EvaluationGraphData | None) -> None:
        if self.data is not data:
            self.data = data
            self._hits.clear()
            self._pixmap = None
            self._render_key = None
            self.update()

    def paintEvent(self, event) -> None:
        ratio = self.devicePixelRatioF()
        key = (self.width(), self.height(), ratio, self.palette().cacheKey(), self.font().key())
        if self._pixmap is None or self._render_key != key:
            self._render_key = key
            self._pixmap = QPixmap(round(self.width() * ratio), round(self.height() * ratio))
            self._pixmap.setDevicePixelRatio(ratio)
            with QPainter(self._pixmap) as painter:
                painter.setFont(self.font())
                self._render(painter)
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._pixmap)

    def _render(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        palette = self.palette()
        base = palette.color(QPalette.ColorRole.Base)
        text = palette.color(QPalette.ColorRole.Text)
        guide = palette.color(QPalette.ColorRole.Mid)
        dark = base.lightness() < 128
        colors = {"black": QColor("#ff827c" if dark else "#ad2c37"),
                  "white": QColor("#83b9ff" if dark else "#1758a0")}
        styles = {"black": Qt.PenStyle.SolidLine, "white": Qt.PenStyle.DashLine}
        painter.fillRect(self.rect(), base)
        self._hits.clear()
        data = self.data
        if data is None:
            return
        font_height = painter.fontMetrics().height()
        axis = QRectF(40, 2 * font_height + 12, self.width() - 54, self.height() - 4 * font_height - 21)
        if axis.width() <= 0 or axis.height() <= 0:
            return

        painter.setPen(text)
        painter.drawText(7, font_height, "先手基準 cp")
        x_legend = max(85, painter.fontMetrics().horizontalAdvance("先手基準 cp") + 15)
        for side in data.ai_seats:
            name = SIDE_NAMES[side]
            painter.setPen(QPen(colors[side], 2, styles[side]))
            painter.drawLine(x_legend, font_height - 4, x_legend + 14, font_height - 4)
            painter.setPen(text)
            painter.drawText(x_legend + 17, font_height, name)
            x_legend += 21 + painter.fontMetrics().horizontalAdvance(name)

        first = data.first_ply
        last = max(first, data.confirmed_plies)
        half_step = axis.width() / (last - first + 1) * 0.5

        def x_at(ply: float) -> float:
            return axis.left() + half_step + (ply - first) * 2 * half_step

        points = data.history.points
        maximum = max((abs(point.black_score.value) for point in points
                       if isinstance(point.black_score, CentipawnScore)), default=0)
        base_step = 10 ** max(2, int(log10(max(1, maximum))) - 1)
        scale = max(base_step, ((maximum + base_step - 1) // base_step) * base_step)

        boundary = data.placement_boundary
        if boundary is not None and first <= boundary < last:
            split = x_at(boundary + 0.5)
            shade = QColor(colors["white"])
            shade.setAlpha(20 if dark else 13)
            painter.fillRect(QRectF(axis.left(), axis.top(), split - axis.left(), axis.height()), shade)
            painter.setPen(QPen(guide, 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(split, axis.top()), QPointF(split, axis.bottom()))
            painter.setPen(text)
            if split - axis.left() >= 2 * font_height:
                painter.drawText(QPointF(axis.left() + 3, axis.top() + font_height), "配置")
            if axis.right() - split >= 2 * font_height:
                painter.drawText(QPointF(split + 3, axis.top() + font_height), "対局")

        painter.setPen(QPen(guide, 1))
        painter.drawRect(axis)
        for level in (scale, 0, -scale):
            y = axis.center().y() - level / scale * axis.height() / 2
            if level == 0:
                painter.drawLine(QPointF(axis.left(), y), QPointF(axis.right(), y))
            value = str(level) if abs(level) < 10000 else f"{level:.1g}"
            painter.setPen(text)
            painter.drawText(QRectF(0, y - font_height / 2, axis.left() - 4, font_height),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, value)
            painter.setPen(QPen(guide, 1))

        painter.setPen(text)
        ticks = (first,) if first == last else (first, last)
        bottom = axis.bottom() + 2
        for index, tick in enumerate(ticks):
            align = Qt.AlignmentFlag.AlignLeft if index == 0 else Qt.AlignmentFlag.AlignRight
            painter.drawText(QRectF(axis.left(), bottom, axis.width(), font_height), align, str(tick))
        painter.drawText(QRectF(axis.left(), bottom + font_height, axis.width(), font_height),
                         Qt.AlignmentFlag.AlignHCenter, "通算手数")

        mate_y = axis.top() - font_height - 3
        if any(isinstance(point.black_score, MateScore) for point in points):
            painter.drawText(QPointF(4, mate_y + 4), "詰み")
        by_side = defaultdict(list)
        for point in points:
            score = point.black_score
            y = (axis.center().y() - score.value / scale * axis.height() / 2
                 if isinstance(score, CentipawnScore) else mate_y)
            location = QPointF(x_at(point.ply), y)
            by_side[point.context.position.side_to_move].append((location, point))
            self._hits.append((location, point))

        dense = len(points) > axis.width() * 2
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, not dense)
        for side, plotted in by_side.items():
            path = QPainterPath()
            previous = None
            for location, point in plotted:
                if (previous is not None and point.ply == previous.ply + 2
                        and isinstance(previous.black_score, CentipawnScore)
                        and isinstance(point.black_score, CentipawnScore)):
                    path.lineTo(location)
                else:
                    path.moveTo(location)
                previous = point
            painter.setPen(QPen(colors[side], 1 if dense else 1.5, styles[side]))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
            plain = QPolygonF([location for location, point in plotted
                               if isinstance(point.black_score, CentipawnScore)
                               and point.black_score.bound is ScoreBound.EXACT])
            dot_pen = QPen(colors[side], 3 if dense else 4)
            dot_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(dot_pen)
            painter.drawPoints(plain)
            painter.setPen(QPen(colors[side], 1.3))
            for location, point in plotted:
                if isinstance(point.black_score, MateScore) or point.black_score.bound is not ScoreBound.EXACT:
                    self._draw_marker(painter, location, point, colors[side], base)

        if not points:
            painter.setPen(text)
            painter.drawText(axis, Qt.AlignmentFlag.AlignCenter, "記録された評価値なし")

    @staticmethod
    def _draw_marker(painter, location, point, color, base) -> None:
        x, y = location.x(), location.y()
        score = point.black_score
        if isinstance(score, MateScore):
            painter.setBrush(color if score.bound is ScoreBound.EXACT else base)
            painter.drawPolygon(QPolygonF([QPointF(x, y - 4), QPointF(x + 4, y),
                                           QPointF(x, y + 4), QPointF(x - 4, y)]))
        elif score.bound is not ScoreBound.EXACT:
            direction = -1 if score.bound is ScoreBound.LOWER else 1
            painter.setBrush(base)
            painter.drawPolygon(QPolygonF([QPointF(x, y + direction * 4), QPointF(x + 3.5, y - direction * 3),
                                           QPointF(x - 3.5, y - direction * 3)]))

    def point_at(self, position: QPointF) -> EvaluationPoint | None:
        nearest, distance = None, 11.0 ** 2
        for location, point in self._hits:
            dx, dy = (position - location).toTuple()
            squared = dx * dx + dy * dy
            if squared <= distance:
                nearest, distance = point, squared
        return nearest

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            point = self.point_at(QPointF(event.pos()))
            if point is None:
                QToolTip.hideText()
            else:
                QToolTip.showText(event.globalPos(), "<p>" + escape(point_details(point)).replace("\n", "<br>") + "</p>", self)
            return True
        return super().event(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and (point := self.point_at(event.position())) is not None:
            self.point_selected.emit(point)
            event.accept()
        else:
            super().mousePressEvent(event)


class EvaluationGraph(QWidget):
    def __init__(self, parent=None, *, expanded: bool = False) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.canvas = EvaluationCanvas(self)
        layout.addWidget(self.canvas, 1)
        self.range = QLabel()
        self.range.setWordWrap(True)
        layout.addWidget(self.range)
        self.details = None
        if expanded:
            self.details = QLabel()
            self.details.setTextFormat(Qt.TextFormat.PlainText)
            self.details.setWordWrap(True)
            self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.canvas.point_selected.connect(self._show_point)
            layout.addWidget(self.details)

    def set_data(self, data: EvaluationGraphData | None) -> None:
        if self.canvas.data is data:
            return
        self.canvas.set_data(data)
        description = ""
        if data is not None:
            description = (f"通算 {data.first_ply}〜{data.confirmed_plies}手"
                           if data.confirmed_plies else "着手未確定")
            if data.placement_boundary:
                description += f"｜配置は{data.placement_boundary}手まで"
            elif data.placement_boundary == 0:
                description += "｜対局"
            elif any(point.context.position.phase == "対局" for point in data.history.points):
                description += "｜配置境界未取得"
            else:
                description += "｜配置中"
            if data.history.evicted_through_ply:
                description += f"\n{data.history.evicted_through_ply}手以前は保持範囲外"
            description += "\n△ 下限　▽ 上限　◆ 詰み"
        self.range.setText(description)
        if self.details is not None and (data is None or not self._selected_is_retained(data)):
            self._selected = None
            self.details.setText("評価点を選ぶと、着手を選択した探索開始局面の評価を確認できます。")

    def _selected_is_retained(self, data: EvaluationGraphData) -> bool:
        selected = getattr(self, "_selected", None)
        return selected is not None and any(point is selected for point in data.history.points)

    def _show_point(self, point: EvaluationPoint) -> None:
        self._selected = point
        self.details.setText(point_details(point))
