from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QProgressBar,
    QPushButton, QSizePolicy, QSplitter, QTabWidget, QTableView, QVBoxLayout, QWidget,
)

from source.gui.ui_style import ElidedLabel, dialog_spacing, readout, result_table, typography
from source.controller.record_analysis_controller import RecordAnalysisController, RecordAnalysisState
from source.engine.search_info import CentipawnScore, MateScore, SearchContext, SearchEngine
from source.engine.search_limits import AnalysisSearchMode
from source.engine.usi_parser import BestMoveKind, ScoreBound, USIIdentity
from source.gui.evaluation_graph import graph_mode_control
from source.gui.pv_conversion import PVConversion, PVRequest
from source.gui.record_analysis_graph import PlotMark, PlotPoint, RecordAnalysisGraph, TimelineSeries
from source.gui.record_analysis_settings import position_text
from source.gui.search_info_text import probability_text, score_text, wdl_source_text, wdl_text
from source.kifu.analysis_session import replay_search_position
from source.kifu.model import PLACEMENT_PLIES, PlacementOnlyRecord
from source.kifu.record_analysis import PositionAnalysis, PositionAnalysisStatus, RecordAnalysis
from source.kifu.replay import ReplaySession


_STATUS = {
    PositionAnalysisStatus.OUT_OF_SCOPE: "範囲外",
    PositionAnalysisStatus.PENDING: "未解析",
    PositionAnalysisStatus.COMPLETE: "成功",
    PositionAnalysisStatus.NO_SCORE: "評価値未取得",
    PositionAnalysisStatus.UNAVAILABLE: "対象外",
    PositionAnalysisStatus.FAILED: "解析失敗",
}
_NON_NUMERIC = {
    PositionAnalysisStatus.NO_SCORE: PlotMark.MISSING,
    PositionAnalysisStatus.PENDING: PlotMark.PENDING,
    PositionAnalysisStatus.FAILED: PlotMark.FAILED,
    PositionAnalysisStatus.UNAVAILABLE: PlotMark.EXCLUDED,
    PositionAnalysisStatus.OUT_OF_SCOPE: PlotMark.EXCLUDED,
}
_STATES = {
    RecordAnalysisState.IDLE: "解析設定を選んでください",
    RecordAnalysisState.RUNNING: "解析中",
    RecordAnalysisState.STOPPING: "停止処理中",
    RecordAnalysisState.PAUSED: "停止中",
    RecordAnalysisState.COMPLETE: "解析完了",
    RecordAnalysisState.FAILED: "解析を中断しました",
    RecordAnalysisState.CLOSING: "終了処理中",
}
_LEGEND = "△下限 ▽上限 ◆詰み ○未取得 ·未解析 ×失敗 □対象外 矢印は表示範囲外"
_WDL_LEGEND = "◆ 探索判定 ◇ 試験的推定 ○ WDL未取得 · 未解析 × 失敗 □ 対象外 ／ 探索不可"
_LIMIT_TEXT = {
    AnalysisSearchMode.MOVETIME: "{:,} ms",
    AnalysisSearchMode.DEPTH: "深さ {:,}",
    AnalysisSearchMode.NODES: "{:,}ノード",
}


def _best_move(result: PositionAnalysis) -> str:
    reply = result.reply
    if reply is None:
        return "—"
    if reply.move is not None:
        return reply.move.to_usi()
    return {BestMoveKind.RESIGN: "投了", BestMoveKind.WIN: "勝利宣言"}.get(reply.kind, "—")


def _evaluation_text(result: PositionAnalysis) -> str:
    return score_text(result.score, short=True) if result.score is not None else _STATUS[result.status]


def _score_pv_differs(result: PositionAnalysis) -> bool:
    reply = result.reply
    if reply is None or result.score_pv_first is None:
        return False
    return result.score_pv_first != (reply.move.to_usi() if reply.move is not None else reply.kind.value)


def _plot_point(analysis: RecordAnalysis, ply: int) -> PlotPoint:
    result = analysis.result(ply)
    score = result.score
    label = f"{position_text(analysis.prepared, ply)}　{_evaluation_text(result)}"
    if result.reason:
        label += f"\n{result.reason}"
    if isinstance(score, CentipawnScore):
        mark = {ScoreBound.EXACT: PlotMark.VALUE, ScoreBound.LOWER: PlotMark.LOWER, ScoreBound.UPPER: PlotMark.UPPER}
        return PlotPoint(mark[score.bound], label, score.value)
    if isinstance(score, MateScore):
        mark = {"black": PlotMark.MATE_BLACK, "white": PlotMark.MATE_WHITE, None: PlotMark.MATE_UNKNOWN}
        return PlotPoint(mark[score.winning_side], label, bounded=score.bound is not ScoreBound.EXACT)
    return PlotPoint(_NON_NUMERIC[result.status], label)


def _win_rate_point(analysis: RecordAnalysis, ply: int) -> PlotPoint:
    result = analysis.result(ply)
    label = position_text(analysis.prepared, ply)
    if (estimate := result.win_rate) is not None:
        wdl = estimate.wdl
        details = f"{label}\n{wdl_text(wdl)}\n{wdl_source_text(wdl, estimate.engine)}\nPV初手 {estimate.pv_first}"
        mark = PlotMark.DECISIVE if wdl.is_decisive else PlotMark.VALUE
        if wdl.experimental is not None:
            mark = PlotMark.EXPERIMENTAL
            details += f"\n{wdl.experimental.accuracy}"
        return PlotPoint(mark, details, wdl.win,
                         source=(estimate.engine, wdl.version, wdl.model_id, wdl.phase, wdl.experimental))
    mark, status = {
        PositionAnalysisStatus.OUT_OF_SCOPE: (PlotMark.EXCLUDED, "対象外"),
        PositionAnalysisStatus.PENDING: (PlotMark.PENDING, "未解析"),
        PositionAnalysisStatus.FAILED: (PlotMark.FAILED, "解析失敗"),
        PositionAnalysisStatus.UNAVAILABLE: (PlotMark.UNAVAILABLE, "探索不可"),
    }.get(result.status, (PlotMark.WDL_MISSING, "WDL未取得 —"))
    return PlotPoint(mark, f"{label}　{status}" + (f"\n{result.reason}" if result.reason else ""))


class RecordResultsModel(QAbstractTableModel):
    HEADERS = ("局面", "次の実着手", "AI最善手", "先手基準の評価値", "深さ", "局面評価の変化", "最善手と比較", "先手勝率")

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.analysis: RecordAnalysis | None = None

    def set_analysis(self, analysis: RecordAnalysis | None) -> None:
        self.beginResetModel()
        self.analysis = analysis
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() or self.analysis is None else self.analysis.prepared.total_plies + 1

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or self.analysis is None:
            return None
        ply, column = index.row(), index.column()
        analysis = self.analysis
        result = analysis.result(ply)
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == 5:
                return "次局面と現在局面の評価値の差"
            if column == 7:
                return _win_rate_point(analysis, ply).label.replace("<", "‹").replace(">", "›")
            return result.reason or self.data(index)
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if column == 0:
            return position_text(analysis.prepared, ply)
        if column == 1:
            return analysis.prepared.move_labels[ply] if ply < analysis.prepared.total_plies else "—"
        if column == 2:
            return _best_move(result)
        if column == 3:
            return _evaluation_text(result)
        if column == 4:
            return "—" if result.depth is None else str(result.depth)
        if column == 5:
            change = analysis.evaluation_change(ply)
            return "—" if change is None else score_text(CentipawnScore(change, ScoreBound.EXACT))
        if column == 7:
            estimate = result.win_rate
            if estimate is None:
                return "—"
            if estimate.wdl.experimental is not None:
                return "参考 " + probability_text(estimate.wdl.win)
            return ("◆ " if estimate.wdl.is_decisive else "") + probability_text(estimate.wdl.win)
        match = analysis.matches_best_move(ply)
        return {None: "—", True: "一致", False: "不一致"}[match]

    def update_result(self, ply: int | None) -> None:
        if ply is not None and ply < self.rowCount():
            self.dataChanged.emit(self.index(max(0, ply - 1), 0), self.index(ply, len(self.HEADERS) - 1))


class RecordAnalysisPanel(QWidget):
    start_requested = Signal()
    stop_requested = Signal()
    resume_requested = Signal()
    close_requested = Signal()
    study_requested = Signal()
    seek_requested = Signal(int)
    save_requested = Signal()
    load_requested = Signal()
    cancel_io_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._selected = 0
        self._processing: int | None = None
        self._table_revision: int | None = None
        self._expanded: QDialog | None = None
        self._expanded_graph: RecordAnalysisGraph | None = None
        self._pv_selection: tuple[int, int, int] | None = None
        self._pv_requests: dict[str | int, PVRequest] = {}
        self._pv = PVConversion("record-analysis-pv")
        self._pv_timer = QTimer(self)
        self._pv_timer.setInterval(60)
        self._pv_timer.timeout.connect(self._show_details)

        layout = QVBoxLayout(self)
        # Leave room for the board at 1100 × 620, including the command bar.
        layout.setContentsMargins(8, 1, 8, 1)
        layout.setSpacing(1)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.start_button = QPushButton("開始…")
        self.stop_button = QPushButton("停止")
        self.resume_button = QPushButton("再開")
        self.study_button = QPushButton("この局面をAI検討…")
        self.close_button = QPushButton("閉じる")
        for button, requested in ((self.start_button, self.start_requested), (self.stop_button, self.stop_requested),
                                  (self.resume_button, self.resume_requested), (self.study_button, self.study_requested),
                                  (self.close_button, self.close_requested)):
            button.clicked.connect(requested)
        for button in (self.start_button, self.stop_button, self.resume_button, self.study_button):
            actions.addWidget(button)
        self.progress = QProgressBar()
        self.progress.setMinimumWidth(90)
        self.progress.setFormat("%v / %m局面")
        actions.addWidget(self.progress, 1)
        actions.addWidget(self.close_button)
        self.summary = ElidedLabel()
        typography(self.summary, 13, bold=True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.summary)
        files = QHBoxLayout()
        self.save_button = QPushButton("解析結果を保存…")
        self.load_button = QPushButton("解析結果を読み込む…")
        self.cancel_io_button = QPushButton("ファイル処理を取消")
        self.archive_status = ElidedLabel()
        typography(self.archive_status, 13)
        self.archive_status.setTextFormat(Qt.TextFormat.PlainText)
        self.archive_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.save_button.clicked.connect(self.save_requested)
        self.load_button.clicked.connect(self.load_requested)
        self.cancel_io_button.clicked.connect(self.cancel_io_requested)
        files.addWidget(self.save_button)
        files.addWidget(self.load_button)
        files.addWidget(self.cancel_io_button)
        files.addWidget(self.archive_status, 1)
        layout.addLayout(files)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        graph_page = QWidget()
        graph_layout = QVBoxLayout(graph_page)
        graph_layout.setContentsMargins(3, 0, 3, 0)
        graph_layout.setSpacing(2)
        self.graph_controls = QWidget()
        graph_controls = QHBoxLayout(self.graph_controls)
        graph_controls.setContentsMargins(0, 0, 0, 0)
        graph_controls.setSpacing(4)
        self.graph_legend = ElidedLabel(_LEGEND)
        typography(self.graph_legend, 13)
        self.graph_legend.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.graph_legend.setToolTip(_LEGEND)
        graph_layout.addWidget(self.graph_legend)
        self.graph_mode = graph_mode_control()
        self.graph_mode.currentIndexChanged.connect(self._set_graph_mode)
        graph_controls.addWidget(self.graph_mode)
        self.axis = self._axis_control()
        self.expand_button = QPushButton("グラフを拡大…")
        self.expand_button.clicked.connect(self.expand)
        graph_controls.addWidget(self.axis)
        graph_controls.addWidget(self.expand_button)
        self.tabs.setCornerWidget(self.graph_controls)
        self.graph = RecordAnalysisGraph()
        self.graph.seek_requested.connect(self.seek_requested)
        graph_layout.addWidget(self.graph, 1)
        self.tabs.addTab(graph_page, "評価値グラフ")

        results = QSplitter(Qt.Orientation.Horizontal)
        self.table = QTableView()
        self.table_model = RecordResultsModel(self.table)
        self.table.setModel(self.table_model)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        result_table(self.table)
        self.table.setAccessibleName("棋譜解析の局面別結果")
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        for column, width in enumerate((135, 105, 90, 132, 48, 102, 100, 84)):
            self.table.setColumnWidth(column, width)
        self.table.horizontalHeader().moveSection(7, 4)
        self.table.selectionModel().currentRowChanged.connect(self._row_changed)
        self.details = QPlainTextEdit()
        readout(self.details)
        self.details.setAccessibleName("選択局面の探索結果と日本語PV")
        results.addWidget(self.table)
        results.addWidget(self.details)
        results.setStretchFactor(0, 2)
        results.setStretchFactor(1, 1)
        self.tabs.addTab(results, "解析結果")
        self.tabs.currentChanged.connect(self._tab_changed)

    def _axis_control(self) -> QComboBox:
        control = QComboBox()
        control.setAccessibleName("評価値グラフの縦軸")
        for label, limit in (("自動", None), ("固定 ±1,000", 1000), ("固定 ±2,000", 2000)):
            control.addItem(label, limit)
        control.currentIndexChanged.connect(lambda index: self._set_axis(index))
        return control

    def _set_axis(self, index: int) -> None:
        with QSignalBlocker(self.axis):
            self.axis.setCurrentIndex(index)
        self.graph.fixed_limit = self.axis.currentData()
        self.graph.update()
        if self._expanded_graph is not None:
            with QSignalBlocker(self._expanded_axis):
                self._expanded_axis.setCurrentIndex(index)
            self._expanded_graph.fixed_limit = self.graph.fixed_limit
            self._expanded_graph.update()

    def _set_graph_mode(self, index: int) -> None:
        with QSignalBlocker(self.graph_mode):
            self.graph_mode.setCurrentIndex(index)
        win_rate = self.graph_mode.currentData()
        legend = _WDL_LEGEND if win_rate else _LEGEND
        self.graph_legend.setText(legend)
        self.graph_legend.setToolTip(legend)
        self.axis.setVisible(not win_rate)
        self.tabs.setTabText(0, "推定勝率グラフ" if win_rate else "評価値グラフ")
        if self.graph.series is not None and self.graph.series.win_rate != win_rate:
            self.graph.series = self._series(self.table_model.analysis, win_rate=win_rate)
        self.graph.setAccessibleName("棋譜解析の推定勝率グラフ" if win_rate else "棋譜解析の評価値グラフ")
        if self._expanded_graph is not None:
            with QSignalBlocker(self._expanded_mode):
                self._expanded_mode.setCurrentIndex(index)
            self._expanded_legend.setText(legend)
            self._expanded_axis.setVisible(not win_rate)
            self._expanded.setWindowTitle(self.graph.accessibleName())
            self._expanded_graph.setAccessibleName(self.graph.accessibleName())
        self._update_graphs()

    def expand(self) -> None:
        if self._expanded is not None:
            self._expanded.raise_()
            self._expanded.activateWindow()
            return
        dialog = self._expanded = QDialog(self)
        dialog.setWindowTitle("棋譜解析の評価値グラフ")
        dialog.resize(840, 450)
        layout = QVBoxLayout(dialog)
        dialog_spacing(layout)
        header = QHBoxLayout()
        self._expanded_legend = QLabel()
        self._expanded_legend.setWordWrap(True)
        typography(self._expanded_legend, 13)
        self._expanded_legend.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        layout.addWidget(self._expanded_legend)
        self._expanded_mode = graph_mode_control()
        self._expanded_mode.currentIndexChanged.connect(self._set_graph_mode)
        header.addWidget(self._expanded_mode)
        self._expanded_axis = self._axis_control()
        header.addWidget(self._expanded_axis)
        close = QPushButton("閉じる")
        close.clicked.connect(dialog.close)
        header.addWidget(close)
        layout.addLayout(header)
        self._expanded_graph = RecordAnalysisGraph(dialog)
        self._expanded_graph.seek_requested.connect(self.seek_requested)
        layout.addWidget(self._expanded_graph, 1)
        dialog.finished.connect(self._expanded_closed)
        self._set_axis(self.axis.currentIndex())
        self._set_graph_mode(self.graph_mode.currentIndex())
        dialog.show()
        self._expanded_graph.setFocus()

    def _expanded_closed(self) -> None:
        self._expanded.deleteLater()
        self._expanded = self._expanded_graph = None

    def _row_changed(self, current: QModelIndex, previous: QModelIndex) -> None:
        if current.isValid():
            self.seek_requested.emit(current.row())

    def _tab_changed(self, index: int) -> None:
        self.graph_controls.setVisible(index == 0)
        if index == 1 and self.table.currentIndex().isValid():
            self.table.scrollTo(self.table.currentIndex(), QAbstractItemView.ScrollHint.PositionAtCenter)
        self._show_details()

    def select_ply(self, ply: int) -> None:
        self._selected = ply
        self._select_row()
        self._update_graphs()
        self._show_details()

    def _select_row(self) -> None:
        index = self.table_model.index(self._selected, 0)
        if index.isValid() and index.row() != self.table.currentIndex().row():
            with QSignalBlocker(self.table.selectionModel()):
                self.table.setCurrentIndex(index)
            if self.table.isVisible():
                self.table.scrollTo(index)

    def refresh(self, controller: RecordAnalysisController, *, can_study: bool, file_busy: bool = False) -> None:
        state, analysis = controller.state, controller.analysis
        if analysis is not self.table_model.analysis:
            self.table_model.set_analysis(analysis)
            self._select_row()
            self.graph.series = self._series(analysis, win_rate=self.graph_mode.currentData())
        elif analysis is not None and self._table_revision != analysis.revision:
            self.table_model.update_result(self._processing)
        self._table_revision = analysis.revision if analysis is not None else None
        self._processing = controller.current_ply
        self.start_button.setEnabled(not file_busy and not controller.busy and state in (
            RecordAnalysisState.IDLE, RecordAnalysisState.COMPLETE, RecordAnalysisState.FAILED,
        ))
        self.start_button.setText("開始…" if analysis is None else "新しい解析…")
        self.stop_button.setEnabled(state is RecordAnalysisState.RUNNING)
        self.resume_button.setEnabled(not file_busy and controller.can_resume)
        self.resume_button.setText("照合して再開…" if controller.needs_engine_choice else "再開")
        self.study_button.setEnabled(can_study)
        self.expand_button.setEnabled(analysis is not None)
        summary = _STATES[state]
        if analysis is None:
            self.progress.setRange(0, 1)
            self.progress.setValue(0)
        else:
            self.progress.setRange(0, len(analysis.plies))
            self.progress.setValue(analysis.processed_count)
            if self._processing is not None:
                summary += f"　{position_text(analysis.prepared, self._processing)}"
            for status in (PositionAnalysisStatus.COMPLETE, PositionAnalysisStatus.NO_SCORE,
                           PositionAnalysisStatus.FAILED, PositionAnalysisStatus.UNAVAILABLE):
                summary += f"　{_STATUS[status]} {analysis.count(status)}"
            settings = analysis.settings
            first, last = analysis.plies[0], analysis.plies[-1]
            summary += f"　範囲 {first}〜{last}手"
            profile = controller.engine_profile
            summary += f"　{_LIMIT_TEXT[settings.mode].format(settings.value)}"
            summary += f"・{profile[1] if profile is not None else settings.multipv}候補"
        if controller.error:
            summary = f"{controller.error}　{summary}"
        self.summary.setText(summary)
        self.progress.setAccessibleName(f"棋譜解析　{summary}")
        self.summary.setToolTip(summary)
        self._update_graphs()
        self._show_details()

    def set_archive_status(self, message: str, *, can_save: bool, can_load: bool, busy: bool) -> None:
        self.archive_status.setText(message)
        self.archive_status.setToolTip(message)
        self.save_button.setEnabled(can_save)
        self.load_button.setEnabled(can_load)
        self.cancel_io_button.setVisible(busy)
        self.close_button.setEnabled(not busy)

    @staticmethod
    def _series(analysis: RecordAnalysis | None, *, win_rate: bool = False) -> TimelineSeries | None:
        if analysis is None:
            return None
        replay = analysis.prepared
        boundary = None if isinstance(replay.record, PlacementOnlyRecord) else replay.placement_plies
        label = "対局手数（配置順未記録）" if replay.placement_plies is None else "確定手数"
        if isinstance(replay.record, PlacementOnlyRecord):
            label = "配置手数"
        metric = _win_rate_point if win_rate else _plot_point
        title = "棋譜解析　先手勝率" if win_rate else "棋譜解析　先手基準 cp"
        return TimelineSeries(title, label, replay.total_plies, boundary, lambda ply: metric(analysis, ply),
                              win_rate, lambda: analysis.revision)

    def _update_graphs(self) -> None:
        self.graph.set_series(self.graph.series, self._selected)
        if self._expanded_graph is not None:
            self._expanded_graph.set_series(self.graph.series, self._selected)

    def _show_details(self) -> None:
        analysis = self.table_model.analysis
        if not self.isVisible() or self.tabs.currentIndex() != 1 or analysis is None:
            self._pv_timer.stop()
            self._pv.cancel()
            self._pv_selection = None
            self._pv_requests.clear()
            if analysis is None:
                self.details.clear()
            return
        ply = self._selected
        result = analysis.result(ply)
        key = id(analysis), ply, id(result)
        if key != self._pv_selection:
            self._pv_selection = key
            self._pv_requests = self._make_pv_requests(analysis, ply, result)
        converted = self._pv.update(self._pv_requests)
        if len(converted) < len(self._pv_requests):
            if not self._pv_timer.isActive():
                self._pv_timer.start()
        else:
            self._pv_timer.stop()
        lines = [position_text(analysis.prepared, ply), f"先手基準　{_evaluation_text(result)}"]
        if (estimate := result.win_rate) is not None:
            depth = estimate.depth if estimate.depth is not None else "—"
            lines.extend((wdl_text(estimate.wdl), wdl_source_text(estimate.wdl, estimate.engine),
                          f"勝率を報告したPVの初手　{estimate.pv_first}｜深さ {depth}"))
            if estimate.wdl.experimental is not None:
                lines.append(estimate.wdl.experimental.accuracy)
        else:
            lines.append(wdl_text(None))
        if result.reason:
            lines.append(result.reason)
        if result.progress is not None:
            time, nodes = result.progress.time_ms, result.progress.nodes
            lines.append(f"探索時間 {f'{time:,} ms' if time is not None else '—'}　"
                         f"ノード数 {f'{nodes:,}' if nodes is not None else '—'}")
        if result.reply is not None:
            best = self._pv_text(converted.get("best")) or _best_move(result)
            lines.append(f"最終bestmove　{best}")
            if _score_pv_differs(result):
                root = self._pv_text(converted.get("score")) or result.score_pv_first
                lines.append(f"評価値を報告したPVの初手　{root}")
        for candidate in result.candidates:
            depth = "—" if candidate.progress.depth is None else str(candidate.progress.depth)
            lines.append(f"\n第{candidate.rank}候補　{score_text(candidate.score, short=True)}　深さ {depth}")
            if candidate.rank != 1:
                estimate = candidate.win_rate
                lines.append(wdl_text(estimate.wdl if estimate is not None else None))
                if estimate is not None:
                    lines.append(wdl_source_text(estimate.wdl, estimate.engine))
            text = self._pv_text(converted.get(candidate.rank))
            if text:
                lines.append(text)
            elif candidate.pv:
                lines.append("読み筋を変換中…")
        text = "\n".join(lines)
        if self.details.toPlainText() != text:
            self.details.setPlainText(text)

    @staticmethod
    def _make_pv_requests(analysis: RecordAnalysis, ply: int, result: PositionAnalysis) -> dict[str | int, PVRequest]:
        replay = ReplaySession(analysis.prepared, ply)
        confirmed = ply if analysis.prepared.placement_plies is not None else ply + PLACEMENT_PLIES
        context = SearchContext(0, SearchEngine(0, USIIdentity()), replay_search_position(replay), confirmed,
                                phase_ply=replay.phase_ply + 1)
        requests = {item.rank: PVRequest(context, tuple(item.pv.split()), item.pv_truncated)
                    for item in result.candidates if item.pv}
        if result.reply is not None and result.reply.move is not None:
            requests["best"] = PVRequest(context, (result.reply.move.to_usi(),), False)
        if _score_pv_differs(result):
            requests["score"] = PVRequest(context, (result.score_pv_first,), False)
        return requests

    @staticmethod
    def _pv_text(pv) -> str:
        if pv is None:
            return ""
        lines = []
        if pv.placements:
            lines.append("配置　" + " ".join(pv.placements))
        if pv.moves:
            lines.append("対局　" + " ".join(pv.moves))
        if pv.diagnostic:
            lines.append(pv.diagnostic)
        return "\n".join(lines)

    @property
    def busy(self) -> bool:
        return self._pv.busy

    def suspend(self) -> None:
        if self._expanded is not None:
            self._expanded.close()
        self._pv_timer.stop()
        self._pv.cancel()
        self._pv_selection = None
        self._pv_requests.clear()

    def shutdown(self) -> None:
        self.suspend()
        self._pv.shutdown()
