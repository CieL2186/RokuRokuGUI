"""Plot the evaluations already recorded for committed AI moves."""

from dataclasses import dataclass
from html import escape
from math import log10
from collections import defaultdict
from enum import Enum

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QComboBox, QLabel, QSizePolicy, QToolTip, QVBoxLayout, QWidget

from source.gui.ui_style import typography
from source.controller.match_search_info import EvaluationHistory, EvaluationPoint, WinRateHistory, WinRatePoint
from source.engine.search_info import CentipawnScore, MateScore
from source.engine.usi_parser import ScoreBound
from source.gui.search_info_text import (
    SIDE_NAMES, engine_name, probability_text, score_text, search_root_text, target_text, wdl_source_text, wdl_text,
)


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


class WinRatePerspective(Enum):
    BLACK = "先手基準"
    OWN = "各AI自身"

    def probability(self, point: WinRatePoint) -> int:
        if self is WinRatePerspective.OWN and point.context.position.side_to_move == "white":
            return point.wdl.loss
        return point.wdl.win


@dataclass(frozen=True, slots=True)
class WinRateGraphData:
    history: WinRateHistory
    confirmed_plies: int
    placement_boundary: int | None
    ai_seats: tuple[str, ...]
    perspective: WinRatePerspective = WinRatePerspective.BLACK

    @property
    def first_ply(self) -> int:
        evicted = self.history.evicted_through_ply
        return min(self.confirmed_plies, evicted + 1) if evicted is not None else 0


GraphData = EvaluationGraphData | WinRateGraphData
GraphPoint = EvaluationPoint | WinRatePoint


def graph_mode_control(*, match: bool = False) -> QComboBox:
    control = QComboBox()
    control.setAccessibleName("グラフの指標")
    if match:
        control.addItem("評価値（先手基準）")
        for perspective in WinRatePerspective:
            control.addItem(f"推定勝率（{perspective.value}）", perspective)
    else:
        control.addItem("評価値", False)
        control.addItem("推定勝率", True)
    return control


def point_details(point: GraphPoint, perspective: WinRatePerspective = WinRatePerspective.BLACK) -> str:
    context = point.context
    if isinstance(point, WinRatePoint):
        side = SIDE_NAMES[context.position.side_to_move]
        subject = f"{side}AI自身" if perspective is WinRatePerspective.OWN else "先手"
        chance = probability_text(perspective.probability(point))
        depth = point.depth if point.depth is not None else "—"
        return (
            f"{side}AI｜探索開始局面　{search_root_text(context)}\n"
            f"表示基準　{perspective.value}｜グラフの値　{subject}の勝率 {chance}\n"
            f"先手基準の内訳　{wdl_text(point.wdl)}\n"
            f"選択手 {point.move.to_usi()}｜深さ {depth}\n"
            f"{wdl_source_text(point.wdl, context.engine)}"
        )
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
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        typography(self, 13)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.data: GraphData | None = None
        self.selected_point: GraphPoint | None = None
        self._hits: list[tuple[QPointF, GraphPoint]] = []
        self._pixmap: QPixmap | None = None
        self._render_key: tuple | None = None

    def sizeHint(self) -> QSize:
        return QSize(210, 164)

    def set_data(self, data: GraphData | None) -> None:
        if self.data is not data:
            self.data = data
            self.setAccessibleName(f"AIの推定勝率グラフ（{data.perspective.value}）" if isinstance(data, WinRateGraphData)
                                   else "先手基準のAI評価値グラフ")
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
        if self.selected_point is not None:
            for location, point in self._hits:
                if point is self.selected_point:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    painter.setPen(QPen(self.palette().color(QPalette.ColorRole.Text), 2))
                    painter.drawEllipse(location, 7, 7)
                    break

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
        win_rate = isinstance(data, WinRateGraphData)
        font_height = painter.fontMetrics().height()
        tick_sample = "100%" if win_rate else "−9,999"
        left = max(40, painter.fontMetrics().horizontalAdvance(tick_sample) + 6)
        axis = QRectF(left, 2 * font_height + 12, self.width() - left - 14, self.height() - 4 * font_height - 21)
        if axis.width() <= 0 or axis.height() <= 0:
            return

        painter.setPen(text)
        own = win_rate and data.perspective is WinRatePerspective.OWN
        title = "先手基準 cp"
        suffix = ""
        if win_rate:
            title = "各AI自身の勝率" if own else "先手勝率（各AIの探索開始局面）"
            suffix = "AI自身" if own else "AI"
        painter.drawText(7, font_height, title)
        x_legend = max(85, painter.fontMetrics().horizontalAdvance(title) + 15)
        legend = [(side, SIDE_NAMES[side] + suffix) for side in data.ai_seats]
        y_legend = font_height
        legend_width = sum(21 + painter.fontMetrics().horizontalAdvance(name) for _, name in legend)
        if x_legend + legend_width > self.width():
            x_legend, y_legend = 7, 2 * font_height
        for side, name in legend:
            painter.setPen(QPen(colors[side], 2, styles[side]))
            painter.drawLine(x_legend, y_legend - 4, x_legend + 14, y_legend - 4)
            painter.setPen(text)
            painter.drawText(x_legend + 17, y_legend, name)
            x_legend += 21 + painter.fontMetrics().horizontalAdvance(name)

        first = data.first_ply
        last = max(first, data.confirmed_plies)
        half_step = axis.width() / (last - first + 1) * 0.5

        def x_at(ply: float) -> float:
            return axis.left() + half_step + (ply - first) * 2 * half_step

        points = data.history.points
        if win_rate:
            ticks_y = ("100%", "50%", "0%")
        else:
            maximum = max((abs(point.black_score.value) for point in points
                           if isinstance(point.black_score, CentipawnScore)), default=0)
            base_step = 10 ** max(2, int(log10(max(1, maximum))) - 1)
            scale = max(base_step, ((maximum + base_step - 1) // base_step) * base_step)
            ticks_y = tuple(str(level) if abs(level) < 10000 else f"{level:.1g}" for level in (scale, 0, -scale))

        boundary = data.placement_boundary
        if boundary is not None and (first < boundary <= last if win_rate else first <= boundary < last):
            split = x_at(boundary if win_rate else boundary + 0.5)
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
        for index, value in enumerate(ticks_y):
            y = axis.top() + index * axis.height() / 2
            if index == 1:
                painter.drawLine(QPointF(axis.left(), y), QPointF(axis.right(), y))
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
                         Qt.AlignmentFlag.AlignHCenter, "探索開始局面（確定手数）" if win_rate else "通算手数")

        if win_rate:
            self._draw_win_rates(painter, axis, x_at, data, colors, styles, text)
            return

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

    def _draw_win_rates(self, painter, axis, x_at, data: WinRateGraphData, colors, styles, text) -> None:
        if not data.history.points:
            painter.setPen(text)
            painter.drawText(axis, Qt.AlignmentFlag.AlignCenter, "推定勝率 —")
            return
        by_side = defaultdict(list)
        for point in data.history.points:
            value = data.perspective.probability(point)
            location = QPointF(x_at(point.ply), axis.bottom() - value * axis.height() / 1000)
            by_side[point.context.position.side_to_move].append((location, point))
            self._hits.append((location, point))
        for side, plotted in by_side.items():
            path = QPainterPath()
            previous = None
            for location, point in plotted:
                if previous is not None and point.follows(previous):
                    path.lineTo(location)
                else:
                    path.moveTo(location)
                previous = point
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(colors[side], 1.5, styles[side]))
            painter.drawPath(path)
            painter.setPen(QPen(colors[side], 1.3))
            painter.setBrush(colors[side])
            for location, point in plotted:
                if point.wdl.is_decisive or point.wdl.experimental is not None:
                    x, y = location.x(), location.y()
                    painter.setBrush(Qt.BrushStyle.NoBrush if point.wdl.experimental is not None else colors[side])
                    painter.drawPolygon(QPolygonF([QPointF(x, y - 4), QPointF(x + 4, y),
                                                   QPointF(x, y + 4), QPointF(x - 4, y)]))
                else:
                    painter.setBrush(colors[side])
                    painter.drawEllipse(location, 2.2, 2.2)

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

    def point_at(self, position: QPointF) -> GraphPoint | None:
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
                self.show_point_tooltip(point, event.globalPos())
            return True
        return super().event(event)

    def show_point_tooltip(self, point: GraphPoint, position) -> None:
        perspective = self.data.perspective if isinstance(self.data, WinRateGraphData) else WinRatePerspective.BLACK
        detail = escape(point_details(point, perspective)).replace("\n", "<br>")
        QToolTip.showText(position, f"<p>{detail}</p>", self)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right) and self._hits:
            points = sorted((point for _, point in self._hits), key=lambda point: point.ply)
            step = -1 if event.key() == Qt.Key.Key_Left else 1
            if self.selected_point is None:
                index = 0 if step > 0 else len(points) - 1
            else:
                index = max(0, min(len(points) - 1, points.index(self.selected_point) + step))
            self.point_selected.emit(points[index])
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and (point := self.point_at(event.position())) is not None:
            self.point_selected.emit(point)
            event.accept()
        else:
            super().mousePressEvent(event)


class EvaluationGraph(QWidget):
    point_selected = Signal(object)

    def __init__(self, parent=None, *, expanded: bool = False) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.canvas = EvaluationCanvas(self)
        self.canvas.point_selected.connect(self._show_point)
        self.selection: GraphPoint | None = None
        layout.addWidget(self.canvas, 1)
        self.range = QLabel()
        self.range.setWordWrap(True)
        self._description = ""
        typography(self.range, 13)
        layout.addWidget(self.range)
        self.details = None
        if expanded:
            self.details = QLabel()
            self.details.setTextFormat(Qt.TextFormat.PlainText)
            typography(self.details)
            self.details.setWordWrap(True)
            self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(self.details)

    def set_data(self, data: GraphData | None) -> None:
        if self.canvas.data is data:
            return
        self.canvas.set_data(data)
        if data is None:
            self.selection = None
        description = ""
        if isinstance(data, WinRateGraphData):
            description = f"探索開始局面　通算{data.first_ply}〜{data.confirmed_plies}手確定"
            if data.placement_boundary:
                description += f"｜{data.placement_boundary}手確定＝配置完了・対局0手"
            description += "｜◆ 探索判定　◇ 試験的推定"
        elif data is not None:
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
        self._description = description
        self._refresh_selection()

    def set_selection(self, point: GraphPoint | None) -> None:
        if self.selection is not point:
            self.selection = point
            self._refresh_selection()

    def _refresh_selection(self) -> None:
        data = self.canvas.data
        win_rate = isinstance(data, WinRateGraphData)
        point = None
        if data is not None and self.selection is not None:
            context = self.selection.context
            point = next((candidate for candidate in data.history.points if candidate.context is context), None)
            if point is None and (context.confirmed_plies >= data.confirmed_plies
                                  or win_rate == isinstance(self.selection, WinRatePoint)):
                self.selection = None
        if self.canvas.selected_point is not point:
            self.canvas.selected_point = point
            self.canvas.update()
        if self.details is None:
            description = self._description
            if point is not None:
                value = (probability_text(data.perspective.probability(point)) if win_rate
                         else score_text(point.black_score, short=True))
                side = SIDE_NAMES[point.context.position.side_to_move]
                description += f"　｜　選択 {point.ply}手・{side}AI {value}"
            self.range.setText(description)
            return
        self.range.setText(self._description)
        if point is not None:
            perspective = data.perspective if win_rate else WinRatePerspective.BLACK
            self.details.setText(point_details(point, perspective))
        elif self.selection is not None and data is not None:
            metric = f"{data.perspective.value}の勝率" if win_rate else "評価値"
            self.details.setText(f"探索開始局面　{search_root_text(self.selection.context)}｜{metric}未取得")
        else:
            self.details.setText("勝率点を選ぶと、推定元と勝・分・敗の確率を確認できます。"
                                 if win_rate else
                                 "評価点を選ぶと、着手を選択した探索開始局面の評価を確認できます。")

    def _show_point(self, point: GraphPoint) -> None:
        self.set_selection(point)
        if self.details is None:
            self.canvas.show_point_tooltip(point, QCursor.pos())
        self.point_selected.emit(point)
