from __future__ import annotations

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QBoxLayout, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
    QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from source.gui.ui_style import dialog_spacing, readout, typography
from source.controller.match_search_info import MatchSearchResult, MatchSearchSnapshot, SearchStatus
from source.engine.search_info import SearchSample
from source.gui.evaluation_graph import EvaluationGraph, GraphData, GraphPoint, WinRatePerspective, graph_mode_control
from source.gui.pv_conversion import PVConversion, PVRequest
from source.gui.search_info_text import (
    SIDE_NAMES, engine_name, score_text, search_root_text, target_text, wdl_source_text, wdl_text,
)
from source.kifu.pv import PrincipalVariation, format_principal_variation


_STATUS_NAMES = {
    SearchStatus.SEARCHING: "探索中",
    SearchStatus.STOPPING: "停止処理中",
    SearchStatus.CANCELLED: "探索中断",
    SearchStatus.MOVE_PENDING: "着手反映待ち",
    SearchStatus.MOVE_PAUSED: "着手反映待ち・一時停止",
    SearchStatus.COMPLETED: "探索完了",
    SearchStatus.ENDED: "終局",
}
_END_NAMES = {"timeout": "時間切れ", "engine_error": "エンジン異常", "illegal_move": "不正着手",
              "internal_error": "内部異常", "interrupted": "対局中断", "checkmate": "詰み",
              "resignation": "投了"}


class _SummaryLabel(QLabel):
    def __init__(self, parent) -> None:
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lines: tuple[str, ...] = ()

    def set_lines(self, lines: tuple[str, ...], details: tuple[str, ...] = ()) -> None:
        if self.lines != lines:
            self.lines = lines
            self._fit()
        tooltip = "\n".join((*lines, *details)).replace("<", "‹").replace(">", "›")
        if tooltip != self.toolTip():
            self.setToolTip(tooltip)

    def _fit(self) -> None:
        metrics = self.fontMetrics()
        text = "\n".join(metrics.elidedText(line, Qt.TextElideMode.ElideRight, self.contentsRect().width())
                         for line in self.lines)
        if self.text() != text:
            self.setText(text)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._fit()


class _DetailArea(QScrollArea):
    def sizeHint(self) -> QSize:
        return QSize(200, 244)


def _primary(result: MatchSearchResult | None):
    if result is None:
        return None
    return next((rank for rank in result.update.snapshot.candidates if rank.rank == 1), None)


def _depth(value: int | None) -> str:
    return str(value) if value is not None else "未取得"


def _sample_label(sample: SearchSample) -> str:
    return f"深さ {_depth(sample.info.progress.depth)}・受信 {sample.sequence}"


class SearchInfoPanel(QWidget):
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pv = PVConversion("pv-notation", lambda *args, **kwargs: format_principal_variation(*args, **kwargs))
        self._rendered_details: dict[str, str] = {}
        self._expanded_graph: EvaluationGraph | None = None
        self._dialog: QDialog | None = None
        self.page_hidden = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 2, 8, 6)
        layout.setSpacing(4)
        self.header = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.header.setSpacing(4)
        layout.addLayout(self.header)
        controls = QHBoxLayout()
        controls.setSpacing(4)
        self.header.addLayout(controls)
        seats = QHBoxLayout()
        seats.setSpacing(8)
        self.header.addLayout(seats, 1)
        self.expand = QToolButton(self)
        self.expand.setText("探索情報　先手基準")
        typography(self.expand, 13, bold=True)
        self.expand.setToolTip("先手基準の評価値・PVとグラフを開閉")
        self.expand.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.expand.setCheckable(True)
        self.expand.setArrowType(Qt.ArrowType.RightArrow)
        controls.addWidget(self.expand, alignment=Qt.AlignmentFlag.AlignTop)
        self.summaries = {side: _SummaryLabel(self) for side in SIDE_NAMES}
        for label in self.summaries.values():
            typography(label, 13)
            seats.addWidget(label, 1, Qt.AlignmentFlag.AlignTop)
        self.experimental_status = _SummaryLabel(self)
        self.experimental_status.hide()
        layout.addWidget(self.experimental_status)
        self.experimental_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.experimental_button = QPushButton("試験の適用条件・精度…")
        self.experimental_button.hide()
        self.experimental_button.clicked.connect(self._show_experimental_conditions)
        controls.addWidget(self.experimental_button, alignment=Qt.AlignmentFlag.AlignTop)
        self._experimental_description = ""

        self.details = _DetailArea(self)
        self.details.setFrameShape(QFrame.Shape.NoFrame)
        self.details.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.details.setWidgetResizable(True)
        layout.addWidget(self.details, 1)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        body_layout.addWidget(self.tabs)
        self.details.setWidget(body)

        numeric = QWidget()
        numeric_layout = QHBoxLayout(numeric)
        numeric_layout.setContentsMargins(4, 4, 4, 4)
        self.columns: dict[str, QWidget] = {}
        self.selections: dict[str, QComboBox] = {}
        self.info_texts: dict[str, QPlainTextEdit] = {}
        for side, label in SIDE_NAMES.items():
            column = QWidget()
            column_layout = QVBoxLayout(column)
            column_layout.setContentsMargins(0, 0, 0, 0)
            column_layout.setSpacing(3)
            selection = QComboBox()
            selection.setAccessibleName(label + "の探索結果")
            selection.setToolTip("自動は現在の結果を優先し、なければ前回の結果を表示")
            selection.addItem(label + "｜自動", None)
            selection.addItem(label + "｜現在", "current")
            selection.addItem(label + "｜前回", "previous")
            selection.currentIndexChanged.connect(lambda _index: self.refresh_requested.emit())
            column_layout.addWidget(selection)
            info_text = QPlainTextEdit()
            readout(info_text)
            info_text.setMinimumHeight(54)
            info_text.setAccessibleName(label + "の評価値・PV・USI原文")
            column_layout.addWidget(info_text, 1)
            numeric_layout.addWidget(column, 1)
            self.columns[side], self.selections[side], self.info_texts[side] = column, selection, info_text
        self.tabs.addTab(numeric, "評価値・PV")

        graph_page = QWidget()
        graph_layout = QVBoxLayout(graph_page)
        graph_layout.setContentsMargins(4, 4, 4, 4)
        self.graph_mode = graph_mode_control(match=True)
        self.graph_mode.currentIndexChanged.connect(self._set_graph_mode)
        graph_layout.addWidget(self.graph_mode, alignment=Qt.AlignmentFlag.AlignLeft)
        self.graph = EvaluationGraph()
        self.graph.point_selected.connect(self._select_graph_point)
        self.graph.canvas.setMinimumHeight(105)
        graph_layout.addWidget(self.graph, 1)
        self.enlarge = QPushButton("グラフを拡大…")
        self.tabs.addTab(graph_page, "グラフ")
        self.tabs.setCornerWidget(self.enlarge)

        self.details.hide()
        self.enlarge.hide()
        self.expand.toggled.connect(self._toggle_details)
        self.tabs.currentChanged.connect(self._change_tab)
        self.enlarge.clicked.connect(self._show_enlarged)
        self.hide()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # Keep both seats' W/D/L values visible when the compact panel is open.
        direction = QBoxLayout.Direction.TopToBottom if self.width() < 800 else QBoxLayout.Direction.LeftToRight
        if self.header.direction() != direction:
            self.header.setDirection(direction)

    def _toggle_details(self, expanded: bool) -> None:
        self.expand.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.details.setVisible(expanded)
        self.refresh_requested.emit()

    def set_experimental_status(self, status: str, description: str) -> None:
        self._experimental_description = description
        self.experimental_status.set_lines((status,) if status else ())
        self.experimental_status.setVisible(bool(status))
        self.experimental_button.setVisible(bool(status))

    def _show_experimental_conditions(self) -> None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("試験的WDLの適用条件と精度")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(self._experimental_description)
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        dialog.button(QMessageBox.StandardButton.Ok).setText("閉じる")
        dialog.exec()

    def _change_tab(self, index: int) -> None:
        self.enlarge.setVisible(index == 1)
        self.refresh_requested.emit()

    def _show_enlarged(self) -> None:
        if self._dialog is None:
            self._dialog = QDialog(self, Qt.WindowType.Window)
            self._dialog.setWindowTitle("AIの探索グラフ")
            self._dialog.setMinimumSize(430, 320)
            self._dialog.resize(760, 500)
            layout = QVBoxLayout(self._dialog)
            dialog_spacing(layout)
            self._expanded_mode = graph_mode_control(match=True)
            self._expanded_mode.setCurrentIndex(self.graph_mode.currentIndex())
            self._expanded_mode.currentIndexChanged.connect(self._set_graph_mode)
            layout.addWidget(self._expanded_mode, alignment=Qt.AlignmentFlag.AlignLeft)
            self._expanded_graph = EvaluationGraph(expanded=True)
            self._expanded_graph.point_selected.connect(self._select_graph_point)
            self._expanded_graph.set_selection(self.graph.selection)
            layout.addWidget(self._expanded_graph)
        self._dialog.show()
        self._dialog.raise_()
        self.refresh_requested.emit()

    def _set_graph_mode(self, index: int) -> None:
        with QSignalBlocker(self.graph_mode):
            self.graph_mode.setCurrentIndex(index)
        if self._dialog is not None:
            with QSignalBlocker(self._expanded_mode):
                self._expanded_mode.setCurrentIndex(index)
        self.refresh_requested.emit()

    @property
    def win_rate_perspective(self) -> WinRatePerspective | None:
        return self.graph_mode.currentData()

    @property
    def expanded_visible(self) -> bool:
        return self._dialog is not None and self._dialog.isVisible()

    @property
    def wants_graph(self) -> bool:
        return self.expanded_visible or (self.details.isVisible() and self.tabs.currentIndex() == 1)

    def refresh_graph(self, data: GraphData) -> None:
        self.graph.set_data(data)
        if self._expanded_graph is not None:
            self._expanded_graph.set_data(data)

    def _select_graph_point(self, point: GraphPoint) -> None:
        self.graph.set_selection(point)
        if self._expanded_graph is not None:
            self._expanded_graph.set_selection(point)

    def clear_graph(self) -> None:
        self.graph.set_data(None)
        if self._expanded_graph is not None:
            self._expanded_graph.set_data(None)

    def reset_match(self) -> None:
        self._cancel_conversion()
        self._rendered_details.clear()
        for editor in self.info_texts.values():
            editor.clear()
        self.clear_graph()
        if self._dialog is not None:
            self._dialog.hide()
        self.expand.setChecked(False)
        self.tabs.setCurrentIndex(0)
        for selection in self.selections.values():
            selection.setCurrentIndex(0)

    def hideEvent(self, event) -> None:
        if not self.page_hidden:
            self.stop_display()
        super().hideEvent(event)

    def stop_display(self) -> None:
        self._cancel_conversion()
        if self._dialog is not None:
            self._dialog.hide()

    def _cancel_conversion(self) -> None:
        self._pv.cancel()

    @property
    def busy(self) -> bool:
        return self._pv.busy

    def shutdown(self) -> None:
        self._pv.shutdown()
        self.hide()

    def refresh(self, snapshot: MatchSearchSnapshot, engines: dict[str, str], idle_status: str) -> None:
        seats = {"black": snapshot.black, "white": snapshot.white}
        for side, label in self.summaries.items():
            seat = seats[side]
            name = SIDE_NAMES[side]
            result = seat.current or seat.previous
            tooltip = ()
            if side not in engines:
                lines = (name + "　人間",)
            elif result is None:
                lines = (f"{name}AI　評価値未取得｜{idle_status}", wdl_text(None, compact=True), engines[side])
            else:
                primary = _primary(result)
                score = primary.latest_score.black_score if primary is not None and primary.latest_score else None
                wdl = primary.latest_wdl.black_wdl if primary is not None and primary.latest_wdl else None
                context = result.update.snapshot.context
                state = _STATUS_NAMES[result.status] if seat.current is not None else "前回"
                target = (f"{context.position.phase}{context.phase_ply}手目"
                          if context.phase_ply is not None else target_text(context))
                secondary = engine_name(context.engine)
                if seat.current is not None and seat.previous is not None:
                    previous = _primary(seat.previous)
                    previous_score = previous.latest_score.black_score if previous and previous.latest_score else None
                    secondary = (f"前回 {score_text(previous_score, short=True)}"
                                 f"（通算{seat.previous.update.snapshot.context.target_ply}手目）｜{secondary}")
                probabilities = wdl_text(wdl, compact=True)
                if wdl is not None and wdl.is_decisive:
                    probabilities = "探索判定｜" + probabilities
                elif wdl is not None and wdl.experimental is not None:
                    probabilities = "試験的推定｜" + probabilities
                lines = (f"{name}AI　{score_text(score, short=True)}｜{state}｜{target}", probabilities, secondary)
                if wdl is not None:
                    tooltip = wdl_source_text(wdl, context.engine), search_root_text(context)
            label.set_lines(lines, tooltip)

        if not self.isVisible() or not self.details.isVisible() or self.tabs.currentIndex() != 0:
            self._cancel_conversion()
            return

        results = {}
        requests = {}
        for side, seat in seats.items():
            self.columns[side].setVisible(side in engines)
            if side in engines:
                choice = self.selections[side].currentData()
                result = (seat.current or seat.previous) if choice is None else getattr(seat, choice)
                results[side] = result
                primary = _primary(result)
                pv = primary.latest_pv if primary is not None else None
                if pv is not None and pv.info.pv:
                    requests[side] = PVRequest(result.update.snapshot.context, pv.info.pv, pv.info.pv_truncated)

        conversions = self._pv.update(requests)
        for side, result in results.items():
            converted = conversions.get(side)
            text = self._detail_text(result, snapshot.end_reason, converted)
            if text != self._rendered_details.get(side):
                editor = self.info_texts[side]
                scroll = editor.verticalScrollBar()
                position = scroll.value()
                self._rendered_details[side] = text
                editor.setPlainText(text)
                scroll.setValue(position)

    def _detail_text(self, result: MatchSearchResult | None, end_reason: str | None,
                     converted: PrincipalVariation | None) -> str:
        if result is None:
            return f"選択した探索結果はありません。\n{wdl_text(None)}"
        snapshot = result.update.snapshot
        context = snapshot.context
        progress = snapshot.progress
        primary = _primary(result)
        score = primary.latest_score if primary is not None else None
        pv = primary.latest_pv if primary is not None else None
        wdl_sample = primary.latest_wdl if primary is not None else None
        wdl = wdl_sample.black_wdl if wdl_sample is not None else None
        lines = [f"{SIDE_NAMES[context.position.side_to_move]}AI｜{target_text(context)}｜{_STATUS_NAMES[result.status]}"]
        if end_reason is not None:
            lines.append("終局理由　" + _END_NAMES.get(end_reason, "対局終了"))
        score_label = score_text(score.black_score if score is not None else None)
        lines.append(f"評価値（先手基準）　{score_label}" + (f"｜{_sample_label(score)}" if score else ""))
        lines.append(wdl_text(wdl))
        if score is not None and pv is not None and score is not pv:
            lines.append("評価値とPVは別のinfo行から取得")

        lines.append("PV　" + (_sample_label(pv) if pv is not None and pv.info.pv else "未取得"))
        if pv is not None and pv.info.pv:
            if converted is None:
                lines.append("変換中…")
            else:
                if converted.placements:
                    lines.append("【配置】" + " ".join(converted.placements))
                if converted.moves:
                    lines.append("【対局】" + " ".join(converted.moves))
                if converted.diagnostic:
                    lines.append(converted.diagnostic)

        if wdl is not None:
            lines.append(f"{wdl_source_text(wdl, context.engine)}｜{search_root_text(context)}")
        if result.update.reply is not None:
            reply = result.update.reply
            bestmove = reply.move.to_usi() if reply.move is not None else reply.kind.value
            lines.append(f"bestmove　{bestmove}")
            if pv is not None and pv.info.pv and pv.info.pv[0] != bestmove:
                lines.append("bestmoveとPVの先頭が異なります。")
        lines.extend((
            f"\n{engine_name(context.engine)}",
            f"{context.confirmed_plies}手確定後の探索開始局面",
            f"探索深さ {_depth(progress.depth)}　選択深さ {_depth(progress.seldepth)}",
            f"時間 {_depth(progress.time_ms)} ms　ノード {_depth(progress.nodes)}　NPS {_depth(progress.nps)}",
        ))
        progress_row = snapshot.latest_progress_info
        if progress_row is not None and progress_row.rank != 1:
            progress_row = None
        originals = dict.fromkeys(
            "info " + row.raw_text for row in (score.info if score else None, pv.info if pv else None,
                                              wdl_sample.info if wdl_sample else None,
                                              progress_row) if row is not None
        )
        if originals:
            lines.extend(("\n元のUSI", *originals))
        return "\n".join(lines)
