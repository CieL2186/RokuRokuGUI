from __future__ import annotations

from collections import Counter
from itertools import chain
from pathlib import Path

from PySide6.QtCore import QRect, QSettings, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QSpinBox, QSplitter, QVBoxLayout, QWidget,
)

from source.gui.ui_style import dialog_spacing, typography
from source.debug_log import (
    PAUSE_EVENT_LABELS, PHASE_LABELS, DebugLogBook, DebugLogInbox, DebugLogLimits, LogContext, LogEntry, LogKind,
    LogLoss, LogSeat, SearchLog, TurnKey, TurnLogState,
)
from source.debug_log_export import (
    ExportFormat, ExportScope, ExportSelection, LogExportCancelled, LogExportError, capture_export, export_destination,
)
from source.gui.debug_log_output import (
    DebugLogExportDialog, DebugLogSaveWorker, DebugLogSettingsDialog, export_file_dialog, overwrite_dialog,
)
from source.gui.debug_log_pane import DebugLogPane, SEAT_LABELS
from source.gui.debug_log_preferences import (
    MODES, RETAINED_ROW_CHOICES, SPLIT_SCALE, fit_geometry, load_preferences, write_preference,
)


_SINGLE_SEATS = {"black": LogSeat.BLACK, "white": LogSeat.WHITE, "system": LogSeat.SYSTEM}
_LOSS_LABELS = {
    LogLoss.WAITING: "取り込み待ち超過", LogLoss.RETENTION: "保持上限による削除", LogLoss.INDEX: "探索索引の削除・未登録",
    LogLoss.TRUNCATED: "本文の省略", LogLoss.OVERSIZED: "USI受信上限超過", LogLoss.DISABLED: "記録停止時の未取り込み",
}
_TURN_MESSAGES = {
    TurnLogState.HUMAN: "人間側のためAI探索ログはありません。",
    TurnLogState.NOT_STARTED: "記録上、この巡の探索は未開始です。",
    TurnLogState.EVICTED: "この探索のログは保持上限により削除されました。",
    TurnLogState.UNKNOWN: "対応する探索を確認できません。",
}


def _search_label(group: SearchLog) -> str:
    labels = [f"探索 {group.context.search_id}"]
    if group.restarted:
        labels.append(PAUSE_EVENT_LABELS[LogKind.SEARCH_RESTARTED])
    if (group.latest_boundary is LogKind.PAUSE_FAILED
            or (group.latest_boundary is LogKind.ERROR and group.cancelled_for_pause)):
        labels.append(PAUSE_EVENT_LABELS[LogKind.PAUSE_FAILED])
    elif group.latest_boundary is LogKind.ERROR:
        labels.append("異常")
    elif group.cancelled_for_pause:
        labels.append(PAUSE_EVENT_LABELS[LogKind.SEARCH_CANCELLED_FOR_PAUSE])
    return " ／ ".join(labels)


class _CatalogSelector(QComboBox):
    opening = Signal()

    def showPopup(self) -> None:
        self.opening.emit()
        super().showPopup()


class DebugWindow(QWidget):
    _REFRESH_EVERY = 4

    def __init__(self, limits: DebugLogLimits = DebugLogLimits(), *, settings: QSettings | None = None) -> None:
        super().__init__()
        self.setWindowTitle("デバッグログ")
        self.resize(900, 620)
        self._settings = settings
        preferences = load_preferences(settings)
        self._saved_geometry = preferences.geometry
        self._geometry_initialized = False
        self._split_ratios = {"vertical": preferences.vertical_split, "horizontal": preferences.horizontal_split}
        self._last_directory = preferences.last_directory
        self._closing = False
        self._dialog: QDialog | None = None
        self.inbox = DebugLogInbox(limits)
        self.journal = DebugLogBook(limits)
        if settings is not None:
            self.journal.set_retained_rows(preferences.retained_rows)
        self._save_worker: DebugLogSaveWorker | None = None
        self._pending: list[LogEntry] = []
        self._display_tick = 0
        self._last_sequence = 0
        self._retention_revision = 0
        self._known_scopes = set()
        self._roles: dict[tuple, tuple[LogSeat, ...]] = {}
        self._latest_match: tuple | None = None
        self._mode: str | None = None

        self.mode_combo = QComboBox()
        for label, value in MODES:
            self.mode_combo.addItem(label, value)
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(preferences.mode))
        self.mode_combo.setAccessibleName("表示方式")
        self.match_combo = _CatalogSelector()
        self.match_combo.addItem("すべての対局", None)
        self.match_combo.setAccessibleName("表示対象の対局")
        self.recording = QCheckBox("記録")
        self.recording.setChecked(preferences.recording)
        self.follow = QCheckBox("自動追従")
        self.follow.setChecked(preferences.follow)
        self.latest = QPushButton("最新へ")
        self.wrap = QCheckBox("折り返し")
        self.wrap.setChecked(preferences.wrap)
        self.details = QCheckBox("詳細ID")
        self.details.setChecked(preferences.details)
        self.clear_button = QPushButton("ログ消去")

        display = QHBoxLayout()
        display.addWidget(self.mode_combo)
        display.addWidget(self.match_combo, 1)
        for widget in (self.recording, self.follow, self.latest, self.wrap, self.details, self.clear_button):
            display.addWidget(widget)

        self.phase_combo = QComboBox()
        for phase, label in PHASE_LABELS.items():
            self.phase_combo.addItem(label, phase)
        self.phase_combo.setCurrentIndex(1)
        self.phase_combo.setToolTip("巡の移動に使うフェーズです。最新表示では両フェーズを確認できます。")
        self.phase_combo.setAccessibleName("移動先のフェーズ")
        self.history_combo = _CatalogSelector()
        self.history_combo.addItem("最新の履歴", None)
        self.history_combo.setAccessibleName("待った前後の履歴")
        self.round_spin = QSpinBox()
        self.round_spin.setRange(1, 1_000_000)
        self.round_spin.setSuffix(" 巡")
        self.round_spin.setKeyboardTracking(False)
        self.round_spin.setAccessibleName("移動先の巡")
        self.previous_round = QPushButton("前の巡")
        self.next_round = QPushButton("次の巡")
        self.jump = QPushButton("移動")
        self.sync = QCheckBox("先後を同期")
        self.sync.setChecked(preferences.sync)
        self.target_combo = QComboBox()
        for seat in (LogSeat.BLACK, LogSeat.WHITE):
            self.target_combo.addItem(SEAT_LABELS[seat], seat)
        self.target_combo.setAccessibleName("移動先の先後")

        navigation = QHBoxLayout()
        for widget in (self.phase_combo, self.history_combo, self.previous_round, self.round_spin,
                       self.next_round, self.jump, self.sync, self.target_combo):
            navigation.addWidget(widget)
        navigation.addStretch(1)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.first_pane = DebugLogPane()
        self.second_pane = DebugLogPane()
        self.splitter.addWidget(self.first_pane)
        self.splitter.addWidget(self.second_pane)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 1)
        self.log_edit = self.first_pane.editor

        self.log_status = QLabel()
        self.log_status.setTextFormat(Qt.TextFormat.PlainText)
        self.log_status.setWordWrap(True)
        self.output_status = QLabel()
        self.output_status.setTextFormat(Qt.TextFormat.PlainText)
        self.output_status.setWordWrap(True)
        self.output_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.output_status.hide()
        self.settings_button = QPushButton("設定…")
        self.save_button = QPushButton("ログを保存…")
        self.cancel_save_button = QPushButton("保存を取り消す")
        self.cancel_save_button.hide()
        actions = QHBoxLayout()
        actions.addWidget(self.log_status, 1)
        actions.addWidget(self.cancel_save_button)
        actions.addWidget(self.settings_button)
        actions.addWidget(self.save_button)
        layout = QVBoxLayout(self)
        dialog_spacing(layout)
        typography(self.log_status, 13)
        typography(self.output_status, 13)
        layout.addLayout(display)
        layout.addLayout(navigation)
        layout.addWidget(self.splitter, 1)
        layout.addLayout(actions)
        layout.addWidget(self.output_status)

        self.mode_combo.currentIndexChanged.connect(self._change_mode)
        self.match_combo.currentIndexChanged.connect(self._change_match)
        self.match_combo.opening.connect(self._refresh_choices)
        self.history_combo.opening.connect(self._refresh_choices)
        self.recording.toggled.connect(self.set_recording)
        self.follow.toggled.connect(self._follow_changed)
        self.latest.clicked.connect(self._go_latest)
        self.wrap.toggled.connect(self._set_wrap)
        self.details.toggled.connect(self._redraw)
        self.clear_button.clicked.connect(self.clear)
        self.phase_combo.currentIndexChanged.connect(self._change_phase)
        self.history_combo.currentIndexChanged.connect(self._navigate)
        self.round_spin.valueChanged.connect(self._navigate)
        self.previous_round.clicked.connect(lambda: self.round_spin.stepBy(-1))
        self.next_round.clicked.connect(lambda: self.round_spin.stepBy(1))
        self.jump.clicked.connect(self._navigate)
        self.sync.toggled.connect(self._toggle_sync)
        self.target_combo.currentIndexChanged.connect(self._change_target)
        self.first_pane.page_requested.connect(lambda delta: self._change_page(self.first_pane, delta))
        self.second_pane.page_requested.connect(lambda delta: self._change_page(self.second_pane, delta))
        self.first_pane.search_combo.currentIndexChanged.connect(lambda: self._change_search(self.first_pane))
        self.second_pane.search_combo.currentIndexChanged.connect(lambda: self._change_search(self.second_pane))
        self.splitter.splitterMoved.connect(self._save_split_ratio)
        for toggle, key in ((self.follow, "follow"), (self.wrap, "wrap"), (self.details, "details"), (self.sync, "sync")):
            toggle.toggled.connect(lambda value, name=key: write_preference(self._settings, name, value))
        self.settings_button.clicked.connect(self._open_settings)
        self.save_button.clicked.connect(self._choose_export)
        self.cancel_save_button.clicked.connect(self._cancel_export)

        self._drain_timer = QTimer(self)
        self._drain_timer.setInterval(limits.drain_interval_ms)
        self._drain_timer.timeout.connect(self._drain)
        self.inbox.set_enabled(preferences.recording)
        if self.inbox.enabled:
            self._drain_timer.start()
        self._change_mode()

    @property
    def export_busy(self) -> bool:
        return self._save_worker is not None and self._save_worker.busy

    def _cancel_export(self) -> None:
        if self._save_worker is not None:
            self._save_worker.cancel()

    def _save_split_ratio(self) -> None:
        if self._mode not in self._split_ratios:
            return
        first, second = self.splitter.sizes()
        if first and second:
            ratio = max(1, min(SPLIT_SCALE - 1, round(first * SPLIT_SCALE / (first + second))))
            self._split_ratios[self._mode] = ratio
            write_preference(self._settings, f"{self._mode}Split", ratio)

    def _restore_split_ratio(self) -> None:
        ratio = self._split_ratios.get(self._mode)
        if ratio is not None:
            self.splitter.setSizes([ratio, SPLIT_SCALE - ratio])

    def _save_geometry(self) -> None:
        if self._geometry_initialized:
            rect = self.normalGeometry()
            if rect.isValid():
                write_preference(self._settings, "geometry", rect)

    def _open_dialog(self, dialog: QDialog, finished) -> None:
        self._dialog = dialog

        def on_finished(code: int) -> None:
            self._dialog = None
            try:
                if not self._closing:
                    finished(code)
            finally:
                dialog.deleteLater()

        dialog.finished.connect(on_finished)
        dialog.open()

    def _open_settings(self) -> None:
        if self._closing or self._dialog is not None or self.export_busy:
            return
        limits = self.journal.limits
        dialog = DebugLogSettingsDialog(self, limits.retained_rows, limits.retained_bytes)

        def finished(code: int) -> None:
            if code == QDialog.DialogCode.Accepted:
                self._set_retained_rows(dialog.rows_combo.currentData())

        self._open_dialog(dialog, finished)

    def _set_retained_rows(self, rows: int) -> None:
        if rows not in RETAINED_ROW_CHOICES:
            return
        before, _ = self.journal.size
        self.journal.set_retained_rows(rows)
        self._pending.clear()
        self._refresh_choices()
        self._redraw()
        write_preference(self._settings, "retainedRows", rows)
        after, _ = self.journal.size
        self._show_output_status(f"保持行数の上限を {rows:,}行に設定しました。" +
                                 (f" {before - after:,}行を削除しました。" if after < before else ""))

    def _export_choices(self) -> list[tuple[str, ExportSelection | None]]:
        panes = self._active_panes()
        turns = [pane.turn for pane in panes if pane.turn is not None]
        matches = {(turn.series_id, turn.match_id) for turn in turns if turn.match_id is not None}
        match = self.match_combo.currentData()
        if match is None and len(matches) == 1:
            match, = matches
        choices = [
            ("保持中の全ログ", ExportSelection(ExportScope.ALL)),
            (f"選択中の対局（対局 {match[1]}）" if match else "選択中の対局（未選択）",
             ExportSelection(ExportScope.MATCH, match=match) if match else None),
            ("先手のみ（全保持範囲）", ExportSelection(ExportScope.SEAT, seat=LogSeat.BLACK)),
            ("後手のみ（全保持範囲）", ExportSelection(ExportScope.SEAT, seat=LogSeat.WHITE)),
            ("システムログのみ（全保持範囲）", ExportSelection(ExportScope.SEAT, seat=LogSeat.SYSTEM)),
        ]
        searches = {}
        for pane in panes:
            if pane.turn is None or pane.page_token is None:
                continue
            displayed_key = pane.page_token[0]
            _, groups = self.journal.turn_logs(pane.turn)
            for group in groups:
                if group.rows and group.context.search_key == displayed_key:
                    searches[displayed_key] = group.context
        if not searches:
            choices.append(("選択中の探索（保存できる探索なし）", None))
        for key, context in searches.items():
            label = f"選択中の探索（対局 {context.match_id}・{SEAT_LABELS[context.seat]}・探索 {context.search_id}）"
            choices.append((label, ExportSelection(ExportScope.SEARCH, search=key)))
        return choices

    def _choose_export(self) -> None:
        if self._closing or self._dialog is not None or self.export_busy:
            return
        dialog = DebugLogExportDialog(self, self._export_choices())

        def finished(code: int) -> None:
            if code == QDialog.DialogCode.Accepted and (selection := dialog.scope_combo.currentData()) is not None:
                self._choose_export_destination(selection, dialog.format_combo.currentData())

        self._open_dialog(dialog, finished)

    def _choose_export_destination(self, selection: ExportSelection, output_format: ExportFormat) -> None:
        dialog = export_file_dialog(self, output_format, self._last_directory)

        def finished(code: int) -> None:
            if code == QDialog.DialogCode.Accepted and (files := dialog.selectedFiles()):
                self._start_export(Path(files[0]), output_format, selection)

        self._open_dialog(dialog, finished)

    def _start_export(self, path: Path, output_format: ExportFormat, selection: ExportSelection) -> bool:
        if self._closing or self.export_busy:
            return False
        try:
            snapshot = capture_export(self.journal, self.inbox, selection)
            destination = export_destination(path, output_format)
        except (LogExportError, ValueError) as error:
            self._show_output_status(f"ログを保存できませんでした。{error}")
            return False
        if self._save_worker is None:
            self._save_worker = DebugLogSaveWorker(self)
            self._save_worker.approval_needed.connect(self._ask_overwrite)
            self._save_worker.completed.connect(self._export_completed)
        if not self._save_worker.submit(destination, output_format, snapshot):
            return False
        self.save_button.setEnabled(False)
        self.settings_button.setEnabled(False)
        self.cancel_save_button.show()
        self._show_output_status("ログを保存中です。取り込み済みの履歴から保存対象を取得しました。")
        return True

    def _ask_overwrite(self, destination: Path) -> None:
        if self._closing:
            self._cancel_export()
            return
        dialog = overwrite_dialog(self, destination)

        def finished(_code: int) -> None:
            self._save_worker.approve(dialog.clickedButton() == dialog.overwrite_button)

        self._open_dialog(dialog, finished)

    def _export_completed(self, result, error) -> None:
        if isinstance(self._dialog, QMessageBox):
            self._dialog.reject()
        self.save_button.setEnabled(not self._closing)
        self.settings_button.setEnabled(not self._closing)
        self.cancel_save_button.hide()
        if result is not None:
            self._last_directory = str(result.destination.parent)
            write_preference(self._settings, "lastSaveDirectory", self._last_directory)
            text = f"ログを {result.rows:,}行保存しました。 {result.destination}"
            if result.warning:
                text += f"\n{result.warning}"
        elif isinstance(error, LogExportCancelled):
            text = "ログ保存を取り消しました。"
        else:
            text = f"ログを保存できませんでした。{error}"
            for note in getattr(error, "__notes__", ()):
                text += f"\n{note}"
        self._show_output_status(text)

    def _show_output_status(self, text: str) -> None:
        self.output_status.setText(text)
        self.output_status.show()

    def append_log(self, text: str) -> None:
        self.inbox.post(LogKind.SYSTEM, text, LogContext())

    def clear(self) -> None:
        self.inbox.clear()
        self.journal.clear()
        self._pending.clear()
        self._last_sequence = 0
        for pane in (self.first_pane, self.second_pane):
            pane.release_document()
        with QSignalBlocker(self.match_combo):
            self.match_combo.setCurrentIndex(0)
        with QSignalBlocker(self.history_combo):
            self.history_combo.setCurrentIndex(0)
        with QSignalBlocker(self.round_spin):
            self.round_spin.setValue(1)
        self._refresh_choices()
        self._go_latest()

    def set_recording(self, enabled: bool) -> None:
        self.inbox.set_enabled(enabled)
        with QSignalBlocker(self.recording):
            self.recording.setChecked(self.inbox.enabled)
        write_preference(self._settings, "recording", self.inbox.enabled)
        if self.inbox.enabled:
            if not self._drain_timer.isActive():
                self._drain_timer.start()
        else:
            self._drain_timer.stop()
        self._render()

    def begin_shutdown(self) -> None:
        self._closing = True
        self.save_button.setEnabled(False)
        self.settings_button.setEnabled(False)
        if self._dialog is not None:
            self._dialog.reject()
        if self._save_worker is not None:
            self._save_worker.seal()

    def shutdown(self) -> None:
        self.begin_shutdown()
        self._save_geometry()
        if self._settings is not None:
            self._settings.sync()
        if self._save_worker is not None:
            self._save_worker.shutdown()
        self._drain_timer.stop()
        self.inbox.close()
        self._pending.clear()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._geometry_initialized:
            self._geometry_initialized = True
            if not self.follow.isChecked():
                for pane in self._active_panes():
                    if pane.turn is None:
                        pane.cutoff = self._last_sequence
            if self._saved_geometry is not None:
                primary = QGuiApplication.primaryScreen()
                screens = QGuiApplication.screens()
                if primary in screens:
                    screens.remove(primary)
                    screens.insert(0, primary)
                rect = QRect(self._saved_geometry)
                rect.setSize(rect.size().expandedTo(self.minimumSizeHint()))
                frame, client = self.frameGeometry(), self.geometry()
                areas = [screen.availableGeometry().adjusted(client.left() - frame.left(), client.top() - frame.top(),
                           client.right() - frame.right(), client.bottom() - frame.bottom()) for screen in screens]
                self.setGeometry(fit_geometry(rect, [area for area in areas if not area.isEmpty()]))
            self._restore_split_ratio()
        self._refresh_choices()
        self._redraw()
        for pane in self._active_panes():
            pane.restore_scroll()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._save_geometry()
        self._pending.clear()
        for pane in (self.first_pane, self.second_pane):
            pane.save_scroll()
            pane.release_document()

    def closeEvent(self, event) -> None:
        if self._dialog is not None:
            self._dialog.reject()
        super().closeEvent(event)

    def _active_panes(self) -> tuple[DebugLogPane, ...]:
        if self.mode_combo.currentData() in ("vertical", "horizontal"):
            return self.first_pane, self.second_pane
        return (self.first_pane,)

    def _change_mode(self) -> None:
        mode = self.mode_combo.currentData()
        split = mode in ("vertical", "horizontal")
        was_split = self._mode in ("vertical", "horizontal")
        self._mode = mode
        write_preference(self._settings, "mode", mode)
        if split:
            orientation = Qt.Orientation.Vertical if mode == "vertical" else Qt.Orientation.Horizontal
            if self.splitter.orientation() != orientation:
                self.splitter.setOrientation(orientation)
            self.first_pane.configure(LogSeat.BLACK, self.wrap.isChecked())
            self.second_pane.configure(LogSeat.WHITE, self.wrap.isChecked())
        else:
            self.first_pane.configure(_SINGLE_SEATS.get(mode), self.wrap.isChecked())
            self.second_pane.release_document()
        self.second_pane.setVisible(split)
        self._restore_split_ratio()
        for widget in (self.phase_combo, self.history_combo, self.round_spin,
                       self.previous_round, self.next_round, self.jump):
            widget.setEnabled(mode != "system")
        self.sync.setEnabled(split)
        self._sync_changed()
        if not (split and was_split):
            self._go_latest()

    def _sync_changed(self) -> None:
        self.target_combo.setEnabled(self.first_pane.seat is None or
                                     (len(self._active_panes()) == 2 and not self.sync.isChecked()))

    def _toggle_sync(self, enabled: bool) -> None:
        self._sync_changed()
        if enabled and len(self._active_panes()) == 2 and any(pane.turn for pane in self._active_panes()):
            self._navigate()

    def _change_target(self) -> None:
        if self.sync.isChecked() or len(self._active_panes()) != 2:
            return
        target = self.target_combo.currentData()
        pane = next(pane for pane in self._active_panes() if pane.seat == target)
        if (turn := pane.turn) is None:
            return
        with QSignalBlocker(self.phase_combo):
            self.phase_combo.setCurrentIndex(self.phase_combo.findData(turn.phase))
        with QSignalBlocker(self.round_spin):
            self.round_spin.setValue(turn.seat_ply)
        self._refresh_choices()
        with QSignalBlocker(self.history_combo):
            index = self.history_combo.findData(turn.undo_generation)
            if index < 0 and turn.undo_generation is not None:
                self.history_combo.addItem(f"待った世代 {turn.undo_generation}（保持範囲外）", turn.undo_generation)
                index = self.history_combo.count() - 1
            self.history_combo.setCurrentIndex(max(index, 0))

    def _set_wrap(self) -> None:
        for pane in self._active_panes():
            pane.configure(pane.seat, self.wrap.isChecked())

    @staticmethod
    def _scope(context: LogContext) -> tuple:
        return context.series_id, context.match_id, context.phase, context.undo_generation

    def _navigation_match(self) -> tuple | None:
        if (match := self.match_combo.currentData()) is not None:
            return match
        panes = self._active_panes()
        pane = panes[0]
        if len(panes) == 2 and self.target_combo.currentData() == LogSeat.WHITE:
            pane = panes[1]
        if pane.turn is not None:
            return pane.turn.series_id, pane.turn.match_id
        return self._latest_match

    def _refresh_choices(self) -> None:
        current = self.match_combo.currentData()
        phase = self.phase_combo.currentData()
        history = self.history_combo.currentData()
        scopes = set()
        roles = {}
        contexts = (entry.context for entry in self.journal.entries())
        for context in chain(self.journal.search_contexts(), contexts):
            if context.match_id is None:
                continue
            scopes.add(self._scope(context))
            if context.ai_seats is not None:
                roles[context.series_id, context.match_id] = context.ai_seats
        matches = {(series, match) for series, match, _, _ in scopes}
        self._latest_match = max(matches, key=lambda item: item[1], default=None)
        selected = self._navigation_match()
        generations = {undo for series, match, entry_phase, undo in scopes
                       if (series, match) == selected and entry_phase == phase and undo is not None}
        self._known_scopes = scopes
        self._roles = roles
        if current is not None:
            matches.add(current)
        match_items = [(f"対局 {match}", (series, match)) for series, match in
                       sorted(matches, key=lambda item: item[1], reverse=True)]
        self._update_selector(self.match_combo, "すべての対局", match_items, current)
        history_items = [(f"待った世代 {generation}", generation) for generation in sorted(generations, reverse=True)]
        if history is not None and history not in generations:
            history_items.append((f"待った世代 {history}（保持範囲外）", history))
        self._update_selector(self.history_combo, "最新の履歴", history_items, history)

    @staticmethod
    def _update_selector(combo: QComboBox, default: str, items: list[tuple[str, object]], current) -> None:
        wanted = [(default, None), *items]
        if wanted == [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]:
            return
        with QSignalBlocker(combo):
            combo.clear()
            for label, value in wanted:
                combo.addItem(label, value)
            combo.setCurrentIndex(next((i for i, (_, value) in enumerate(wanted) if value == current), 0))

    def _change_match(self) -> None:
        with QSignalBlocker(self.history_combo):
            self.history_combo.setCurrentIndex(0)
        self._go_latest()
        self._refresh_choices()

    def _change_phase(self) -> None:
        with QSignalBlocker(self.history_combo):
            self.history_combo.setCurrentIndex(0)
        self._refresh_choices()
        self._navigate()

    def _navigate(self) -> None:
        if self.mode_combo.currentData() == "system":
            return
        self._refresh_choices()
        match = self._navigation_match()
        if match is None:
            for pane in self._active_panes():
                pane.note.setText("移動できる対局ログがありません。")
            return
        phase = self.phase_combo.currentData()
        generation = self.history_combo.currentData()
        if generation is None and self.history_combo.count() > 1:
            generation = self.history_combo.itemData(1)
        panes = self._active_panes()
        target = self.target_combo.currentData()
        for pane in panes:
            if len(panes) == 2 and not self.sync.isChecked() and pane.seat != target:
                continue
            turn = TurnKey(*match, generation, phase, pane.seat or target, self.round_spin.value())
            if pane.turn != turn:
                pane.set_search_choices([])
            pane.turn = turn
            pane.cutoff = None
            pane.page = 0
            pane.page_token = None
            pane.search_seen = False
            self._render_turn(pane)
        self._update_status()

    def _change_page(self, pane: DebugLogPane, delta: int) -> None:
        if pane.turn is not None:
            pane.page = max(0, pane.page + delta)
            self._render_turn(pane)
            self._update_status()

    def _change_search(self, pane: DebugLogPane) -> None:
        pane.page = 0
        self._render_turn(pane)
        self._update_status()

    def _follow_changed(self) -> None:
        if self.follow.isChecked():
            self._go_latest()
        else:
            for pane in self._active_panes():
                if pane.showing_latest():
                    pane.cutoff = self._last_sequence
            self._redraw()

    def _go_latest(self) -> None:
        was_browsing = any(pane.turn is not None for pane in self._active_panes())
        for pane in self._active_panes():
            pane.go_live()
            if not self.follow.isChecked():
                pane.cutoff = self._last_sequence
            if self.isVisible():
                self._render_tail(pane, jump_to_end=True)
        if was_browsing:
            with QSignalBlocker(self.history_combo):
                self.history_combo.setCurrentIndex(0)
            self._refresh_choices()
        self._update_status()

    def _redraw(self) -> None:
        if self.isVisible():
            self._render(force=True)

    def _drain(self) -> None:
        batch = self.journal.drain(self.inbox)
        if batch:
            self._last_sequence = batch[-1].sequence
        if self.isVisible():
            self._pending.extend(batch)
            self._display_tick = (self._display_tick + 1) % self._REFRESH_EVERY
            if self._display_tick == 0:
                self._render()

    def _render(self, force: bool = False) -> None:
        if not self.isVisible():
            return
        batch, self._pending = self._pending, []
        if any(entry.context.match_id is not None and self._scope(entry.context) not in self._known_scopes
               for entry in batch):
            self._refresh_choices()
        retention_changed = self._retention_revision != self.journal.retention_revision
        self._retention_revision = self.journal.retention_revision
        for pane in self._active_panes():
            evicted = retention_changed and pane.has_evicted_rows(self.journal.is_retained)
            if (turn := pane.turn) is not None:
                related = any(entry.context.turn_key == turn for entry in batch)
                choices_may_be_evicted = retention_changed and pane.search_combo.count() > 0
                if force or evicted or related or choices_may_be_evicted or (pane.page_token is None and any(
                    (entry.context.series_id, entry.context.match_id) == (turn.series_id, turn.match_id)
                    for entry in batch
                )):
                    self._render_turn(pane)
            elif force or evicted:
                self._render_tail(pane, evicted=evicted)
            elif pane.showing_latest() and batch:
                visible = [entry for entry in batch if entry.sequence > pane.last_sequence
                           and self._matches_pane(entry, pane) and self.journal.is_retained(entry.sequence)]
                if visible:
                    pane.note.clear()
                    pane.render(visible, reset=False, details=self.details.isChecked(), follow=True)
        self._update_status()

    def _matches_pane(self, entry: LogEntry, pane: DebugLogPane) -> bool:
        match = self.match_combo.currentData()
        context = entry.context
        return ((pane.seat is None or context.seat == pane.seat)
                and (match is None or (context.series_id, context.match_id) == match))

    def _render_tail(self, pane: DebugLogPane, *, jump_to_end: bool = False, evicted: bool = False) -> None:
        recent = []
        size = 0
        for entry in self.journal.entries(newest_first=True):
            if ((pane.cutoff is not None and entry.sequence > pane.cutoff) or not self._matches_pane(entry, pane)):
                continue
            if len(recent) >= pane.PAGE_ROWS or size + entry.text_bytes > pane.PAGE_BYTES:
                break
            recent.append(entry)
            size += entry.text_bytes
        pane.set_page_controls(1)
        pane.render(reversed(recent), reset=True, details=self.details.isChecked(),
                    follow=jump_to_end or pane.showing_latest())
        if pane.cutoff is not None:
            pane.note.setText("閲覧中のログの一部が保持上限により削除されました。" if evicted
                              else "過去ログを表示中。最新へ戻るには「最新へ」を押してください。")
        elif recent:
            pane.note.clear()
        else:
            match = self.match_combo.currentData() or self._latest_match
            roles = self._roles.get(match)
            if roles is not None and pane.seat in (LogSeat.BLACK, LogSeat.WHITE) and pane.seat not in roles:
                pane.note.setText(_TURN_MESSAGES[TurnLogState.HUMAN])
            else:
                pane.note.setText("表示できるログがありません。")

    def _render_turn(self, pane: DebugLogPane) -> None:
        turn = pane.turn
        assert turn is not None
        location = f"対局 {turn.match_id} ／ {PHASE_LABELS.get(turn.phase, 'フェーズ不明')} 第{turn.seat_ply}巡"
        if self.history_combo.count() > 2 and turn.undo_generation is not None:
            location += f" ／ 待った世代 {turn.undo_generation}"
        state, groups = self.journal.turn_logs(turn)
        if state is not TurnLogState.AVAILABLE:
            pane.set_search_choices([])
            pane.release_document()
            pane.set_page_controls(1)
            message = _TURN_MESSAGES[state]
            if state is TurnLogState.UNKNOWN and pane.search_seen:
                message = "選択していた探索ログは現在の保持範囲にありません。"
            pane.note.setText(f"{location}　{message}")
            return
        retained = {group.context.search_key: group for group in groups if group.rows}
        if len(retained) > 1 or pane.search_combo.count():
            pane.set_search_choices([(_search_label(group), key) for key, group in retained.items()])
            group = retained.get(pane.search_combo.currentData())
            if group is None:
                pane.release_document()
                pane.set_page_controls(1)
                prompt = "対応する探索が複数あります。" if len(retained) > 1 else "保持中の探索があります。"
                pane.note.setText(f"{location}　{prompt} 本文を表示する探索を選んでください。")
                return
        else:
            group, = retained.values()
        search_key = group.context.search_key
        entries = sorted((entry for entry in self.journal.entries() if entry.context.search_key == search_key),
                         key=lambda entry: (entry.monotonic_ns, entry.sequence))
        pane.search_seen = True

        # Leave space for one heading and the per-line direction and seat labels.
        starts = [0]
        size = 0
        for index, entry in enumerate(entries):
            weight = entry.text_bytes + 64
            if index - starts[-1] >= pane.PAGE_ROWS - 1 or size + weight > pane.PAGE_BYTES - 2048:
                starts.append(index)
                size = 0
            size += weight
        pane.page = min(pane.page, len(starts) - 1)
        pane.set_page_controls(len(starts))
        end = starts[pane.page + 1] if pane.page + 1 < len(starts) else len(entries)
        page = entries[starts[pane.page]:end]
        token = (search_key, pane.page, self.details.isChecked(), tuple(entry.sequence for entry in page))
        if pane.page_token != token:
            same_page = pane.page_token is not None and pane.page_token[:2] == token[:2]
            if not same_page:
                pane.release_document()
            pane.render(page, reset=True, details=self.details.isChecked(), follow=False)
            pane.page_token = token
        note = location
        if len(starts) > 1:
            note += f"　{pane.page + 1} / {len(starts)} ページ"
        if group.partial or not group.start_observed:
            note += "　探索ログの一部が欠落しています。"
        pane.note.setText(note)

    def _update_status(self) -> None:
        _, _, waiting_losses = self.inbox.stats()
        totals = Counter()
        for (loss, _seat, _kind), count in (waiting_losses + self.journal.losses).items():
            totals[loss] += count
        retained, size = self.journal.size
        display_rows = sum(pane.row_count for pane in self._active_panes())
        limits = self.journal.limits
        status = (f"表示 {display_rows:,}行　保持 {retained:,} / {limits.retained_rows:,}行"
                  f"　{size / 1024:,.1f} KiB / {limits.retained_bytes / (1024 * 1024):g} MiB")
        if not self.inbox.enabled:
            status += "　記録停止中"
        if totals:
            status += "\n" + " / ".join(f"{_LOSS_LABELS[loss]} {count:,}件" for loss, count in totals.items())
        if status != self.log_status.text():
            self.log_status.setText(status)
