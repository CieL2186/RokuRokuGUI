"""Full-width MultiPV table for an analysis study."""

from __future__ import annotations

from PySide6.QtCore import Qt, QSignalBlocker, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHeaderView, QHBoxLayout, QPlainTextEdit,
    QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from source.gui.ui_style import ElidedLabel, dialog_spacing, readout, result_table, typography
from source.controller.analysis_controller import AnalysisState
from source.engine.ai_worker import AnalysisCapabilities
from source.engine.search_info import RankedSearchResult, SearchProgress, SearchSnapshot
from source.gui.pv_conversion import PVConversion, PVRequest
from source.gui.search_info_text import engine_name, probability_text, score_text, search_root_text, wdl_source_text, wdl_text
from source.kifu.pv import PrincipalVariation


_STATUS = {
    AnalysisState.IDLE: "開始待ち",
    AnalysisState.STARTING: "エンジン準備中",
    AnalysisState.READY: "局面待ち",
    AnalysisState.SEARCHING: "探索中",
    AnalysisState.STOPPING: "探索の停止処理中…",
    AnalysisState.STOPPED: "探索停止中",
    AnalysisState.COMPLETE: "探索完了",
    AnalysisState.CLOSING: "エンジン回収中…",
    AnalysisState.FAILED: "エンジン異常",
}


def _number(value: int | None) -> str:
    return f"{value:,}" if value is not None else "未取得"


def _statistics(progress: SearchProgress) -> str:
    time = f"{progress.time_ms / 1000:.2f} 秒" if progress.time_ms is not None else "未取得"
    return f"時間 {time}　ノード {_number(progress.nodes)}　NPS {_number(progress.nps)}"


def _pv_lines(converted: PrincipalVariation | None) -> tuple[str, ...]:
    if converted is None:
        return ()
    lines = []
    if converted.placements:
        lines.append("配置　" + " ".join(converted.placements))
    if converted.moves:
        lines.append("対局　" + " ".join(converted.moves))
    if converted.diagnostic:
        lines.append(converted.diagnostic)
    return tuple(lines)


class AnalysisPanel(QWidget):
    start_requested = Signal()
    stop_requested = Signal()
    settings_requested = Signal()
    close_requested = Signal()
    pv_requested = Signal(int, object)

    def __init__(self) -> None:
        super().__init__()
        self._pv = PVConversion("analysis-pv-notation")
        self._snapshot: SearchSnapshot | None = None
        self._converted: dict[int, PrincipalVariation] = {}
        self._batch_ready = True
        self._previewing = False
        self._ending = False
        self._rendered = ()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 6)
        layout.setSpacing(4)
        toolbar = QHBoxLayout()
        layout.addLayout(toolbar)
        self.status = ElidedLabel(self)
        typography(self.status, bold=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(self.status, 1)
        self.start_button = QPushButton("開始", self)
        self.stop_button = QPushButton("停止", self)
        self.settings_button = QPushButton("設定…", self)
        self.close_button = QPushButton("検討終了", self)
        for button, signal in ((self.start_button, self.start_requested), (self.stop_button, self.stop_requested),
                               (self.settings_button, self.settings_requested), (self.close_button, self.close_requested)):
            toolbar.addWidget(button)
            button.clicked.connect(signal)

        self.table = QTableWidget(0, 6, self)
        self.table.setHorizontalHeaderLabels(("順位", "候補手", "評価値（先手基準）", "深さ", "読み筋", "先手勝率"))
        self.table.horizontalHeaderItem(2).setToolTip("正の値は先手寄り。≥ は下限、≤ は上限です。")
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        result_table(self.table)
        self.table.verticalHeader().hide()
        for column in range(4):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setMinimumHeight(75)
        self.table.setAccessibleName("AI検討の候補手と読み筋")
        self.table.setAccessibleDescription("候補を選んで「読み筋を見る」でPVを再生")
        layout.addWidget(self.table, 1)

        footer = QHBoxLayout()
        layout.addLayout(footer)
        self.stats = ElidedLabel(self)
        self.stats.setTextFormat(Qt.TextFormat.PlainText)
        self.stats.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        footer.addWidget(self.stats, 1)
        self.detail_button = QPushButton("探索詳細…", self)
        self.preview_button = QPushButton("読み筋を見る", self)
        footer.addWidget(self.detail_button)
        footer.addWidget(self.preview_button)
        self.table.currentCellChanged.connect(self._update_selection)
        self.table.cellDoubleClicked.connect(self._request_preview)
        self.preview_button.clicked.connect(self._request_preview)
        self.detail_button.clicked.connect(self._show_details)
        self.hide()

    @property
    def busy(self) -> bool:
        return self._pv.busy

    def clear(self) -> None:
        self._pv.cancel()
        self._snapshot = None
        self._converted.clear()
        self._batch_ready = True
        self._rendered = ()
        self.table.setRowCount(0)
        self.stats.clear()
        self._update_selection()

    def shutdown(self) -> None:
        self.clear()
        self._pv.shutdown()
        self.hide()

    def refresh(
        self, snapshot: SearchSnapshot | None, state: AnalysisState, capability: AnalysisCapabilities | None,
        requested: int, *, previewing: bool, ending: bool, automatic: bool, blocked: str | None,
        error: str | None,
    ) -> None:
        previous = self._snapshot
        self._previewing, self._ending = previewing, ending
        if ending or (snapshot is None and not previewing):
            self.clear()
        elif snapshot is not None and not previewing:
            # Keep one displayed batch until its notation is ready, even if the mailbox has newer info.
            if self._snapshot is None or self._snapshot.context is not snapshot.context or self._batch_ready:
                self._snapshot = snapshot
        shown = self._snapshot
        status = ("エンジン回収中…" if ending else "PV再生中・起点の候補" if previewing
                  else error or blocked or _STATUS[state])
        if shown is not None:
            status += f"　｜　{search_root_text(shown.context)}　｜　{engine_name(shown.context.engine)}"
        self.status.setText(status)
        self.status.setToolTip(status)
        self.start_button.setEnabled(not ending and not previewing and blocked is None
                                     and state not in (AnalysisState.STARTING, AnalysisState.CLOSING, AnalysisState.SEARCHING))
        self.stop_button.setEnabled(not ending and not previewing and automatic)
        self.close_button.setEnabled(not ending)
        self.settings_button.setEnabled(not ending and state is not AnalysisState.CLOSING)
        if shown is not None and (shown is not previous or not self._batch_ready):
            self._render_snapshot(shown)
        details = _statistics(shown.progress) if shown is not None else ""
        if capability is not None:
            observed = len(shown.candidates) if shown is not None else 0
            count = f"候補 {observed} / {capability.candidate_count}"
            if capability.multipv_option is None:
                count += "（MultiPV未対応、または設定可能範囲なし）"
            elif requested != capability.candidate_count:
                count += f"（設定 {requested}、エンジン対応範囲を適用）"
            details = f"{count}　｜　{details}" if details else count
        self.stats.setText(details)
        self.stats.setToolTip(details)
        self._update_selection()

    def _render_snapshot(self, snapshot: SearchSnapshot) -> None:
        requests = {}
        rows = []
        for candidate in snapshot.candidates:
            sample = candidate.analysis_sample
            if sample is not None:
                wdl = sample.black_wdl if sample is candidate.latest_wdl else None
                rows.append((candidate.rank, sample, wdl))
                if sample.info.pv:
                    requests[candidate.rank] = PVRequest(snapshot.context, sample.info.pv, sample.info.pv_truncated)
        self._converted = self._pv.update(requests)
        self._batch_ready = len(self._converted) == len(requests)
        cells = []
        pv_tips = []
        wdl_tips = []
        for rank, sample, wdl in rows:
            converted = self._converted.get(rank)
            lines = _pv_lines(converted)
            if converted is not None:
                labels = (*converted.placements, *converted.moves)
                lead = labels[0] if labels else "未取得"
            else:
                lead = sample.info.pv[0] if sample.info.pv else "未取得"
            pv = "　｜　".join(lines) if lines else ("変換中…" if sample.info.pv else "未取得")
            pv_tips.append("\n".join(line if len(line) <= 110 else line[:110] + "…（全文は探索詳細）"
                                      for line in lines) or pv)
            win_rate = "—" if wdl is None else ("◆ " if wdl.is_decisive else "") + probability_text(wdl.win)
            cells.append((str(rank), lead, score_text(sample.black_score, short=True),
                          _number(sample.info.progress.depth), pv, win_rate))
            tooltip = wdl_text(wdl)
            if wdl is not None:
                tooltip += f"\n{wdl_source_text(wdl, snapshot.context.engine)}\n{search_root_text(snapshot.context)}"
            wdl_tips.append(tooltip.replace("<", "‹").replace(">", "›"))
        rendered = tuple(cells), tuple(pv_tips), tuple(wdl_tips)
        if rendered == self._rendered:
            return
        self._rendered = rendered
        old_row = self.table.currentRow()
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(cells))
            for row, values in enumerate(cells):
                for column, value in enumerate(values):
                    item = self.table.item(row, column)
                    if item is None:
                        item = QTableWidgetItem()
                        self.table.setItem(row, column, item)
                    if item.text() != value:
                        item.setText(value)
                    if column == 4 and item.toolTip() != pv_tips[row]:
                        item.setToolTip(pv_tips[row])
                    elif column == 5 and item.toolTip() != wdl_tips[row]:
                        item.setToolTip(wdl_tips[row])
            if cells and (old_row < 0 or old_row >= len(cells)):
                self.table.selectRow(0)

    def _selected(self) -> RankedSearchResult | None:
        selected = self.table.item(self.table.currentRow(), 0)
        if selected is None or self._snapshot is None:
            return None
        rank = int(selected.text())
        return next((candidate for candidate in self._snapshot.candidates if candidate.rank == rank), None)

    def _update_selection(self) -> None:
        candidate = self._selected()
        sample = candidate.analysis_sample if candidate is not None else None
        self.detail_button.setEnabled(not self._ending and sample is not None)
        self.preview_button.setEnabled(not self._ending and not self._previewing and sample is not None and bool(sample.info.pv))

    def _request_preview(self) -> None:
        candidate = self._selected()
        if self.preview_button.isEnabled() and candidate is not None:
            self.pv_requested.emit(candidate.rank, self._snapshot)

    def detail_text(self) -> str:
        candidate = self._selected()
        if candidate is None or (sample := candidate.analysis_sample) is None:
            return ""
        depth = sample.info.progress
        wdl = sample.black_wdl if sample is candidate.latest_wdl else None
        context = self._snapshot.context
        lines = [f"第{candidate.rank}候補　{score_text(sample.black_score)}", wdl_text(wdl),
                 f"読み筋の起点　{search_root_text(context)}", *_pv_lines(self._converted.get(candidate.rank))]
        if wdl is not None:
            lines.append(wdl_source_text(wdl, context.engine))
        lines.extend((f"深さ {_number(depth.depth)}　選択深さ {_number(depth.seldepth)}", _statistics(depth),
                      "", "探索全体", _statistics(self._snapshot.progress),
                      "", "元のUSI"))
        rows = (sample.info, candidate.latest_score.info if candidate.latest_score else None,
                candidate.latest_pv.info if candidate.latest_pv else None, self._snapshot.latest_progress_info)
        lines.extend(dict.fromkeys("info " + row.raw_text for row in rows if row is not None))
        return "\n".join(lines)

    def _show_details(self) -> None:
        text = self.detail_text()
        if not text:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("AI検討の探索詳細")
        dialog.resize(660, 380)
        layout = QVBoxLayout(dialog)
        dialog_spacing(layout)
        details = QPlainTextEdit(dialog)
        readout(details)
        details.setPlainText(text)
        layout.addWidget(details)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("閉じる")
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()
        dialog.deleteLater()
