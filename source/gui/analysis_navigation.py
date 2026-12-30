"""The existing style of move list, with explicit study and PV rows."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, QSignalBlocker, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QGridLayout, QLabel, QListWidgetItem, QPushButton, QVBoxLayout, QWidget

from source.gui.ui_style import typography
from source.controller.analysis_study import AnalysisStudy
from source.core.move import Move
from source.engine.search_info import SearchPosition
from source.gui.move_list_widget import MoveListWidget
from source.gui.search_info_text import SIDE_NAMES
from source.kifu.model import GameRecord, PLACEMENT_PLIES, PlacementMove
from source.kifu.notation import Ki2NotationError, format_move, format_placement
from source.kifu.pv import PVReplay
from source.kifu.replay import ReplaySession


def _line_labels(moves: tuple[Move, ...], position_at: Callable[[int], SearchPosition], phase_ply: int) -> tuple[str, ...]:
    root = position_at(0)
    previous_to = (root.previous_move.to_square if root.phase == "対局" and phase_ply and root.previous_move else None)
    labels = []
    for i, move in enumerate(moves):
        seed = position_at(i)
        try:
            if seed.phase == "配置":
                label = format_placement(PlacementMove(seed.side_to_move, move.drop_piece, move.to_square))
            else:
                label = format_move(seed.to_position(), move, previous_to, show_nonpromotion=True)
        except (Ki2NotationError, ValueError):
            label = move.to_usi()
        labels.append(label)
        previous_to = move.to_square if seed.phase == "対局" else None
    return tuple(labels)


class AnalysisNavigation(QWidget):
    seek_requested = Signal(str, int)
    step_requested = Signal(int)
    endpoint_requested = Signal(bool)
    return_requested = Signal()
    adopt_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._base_rows = self._total_plies = 0
        self._extra_rows: dict[int, tuple[str, int]] = {}
        self._variation_key: tuple[int, tuple[Move, ...]] | None = None
        self._preview: PVReplay | None = None
        self._variation_labels: tuple[str, ...] = ()
        self._preview_labels: tuple[str, ...] = ()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.setAccessibleName("AI検討モード")
        self.position_label = QLabel(self)
        self.position_label.setTextFormat(Qt.TextFormat.PlainText)
        typography(self.position_label, bold=True)
        layout.addWidget(self.position_label)
        buttons = QGridLayout()
        buttons.setSpacing(4)
        layout.addLayout(buttons)
        self.first_button = QPushButton("初期局面", self)
        self.last_button = QPushButton("最終局面", self)
        self.back_button = QPushButton("1手戻る", self)
        self.next_button = QPushButton("1手進む", self)
        self.back_button.setToolTip("1手戻る（←）")
        self.next_button.setToolTip("1手進む（→）")
        for i, button in enumerate((self.first_button, self.last_button, self.back_button, self.next_button)):
            buttons.addWidget(button, i // 2, i % 2)
        self.return_button = QPushButton("元棋譜に戻る", self)
        self.adopt_button = QPushButton("この局面から検討", self)
        layout.addWidget(self.return_button)
        layout.addWidget(self.adopt_button)
        self.diagnostic = QLabel(self)
        self.diagnostic.setTextFormat(Qt.TextFormat.PlainText)
        self.diagnostic.setWordWrap(True)
        layout.addWidget(self.diagnostic)
        self.move_list = MoveListWidget(follow_selection_on_resize=True)
        self.move_list.setUniformItemSizes(True)
        self.move_list.setMinimumHeight(72)
        layout.addWidget(self.move_list, 1)

        self.move_list.currentRowChanged.connect(self._on_row)
        self.first_button.clicked.connect(lambda: self.endpoint_requested.emit(False))
        self.last_button.clicked.connect(lambda: self.endpoint_requested.emit(True))
        self.back_button.clicked.connect(lambda: self.step_requested.emit(-1))
        self.next_button.clicked.connect(lambda: self.step_requested.emit(1))
        self.return_button.clicked.connect(self.return_requested)
        self.adopt_button.clicked.connect(self.adopt_requested)
        self._navigation_keys = []
        for key, step in ((Qt.Key.Key_Left, -1), (Qt.Key.Key_Right, 1)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setEnabled(False)
            shortcut.activated.connect(lambda delta=step: self.step_requested.emit(delta))
            self._navigation_keys.append(shortcut)

    def show_record(self, replay: ReplaySession | None) -> None:
        if replay is None:
            self.move_list.set_replay_moves((), placement_plies=0, has_battle=False)
            self._total_plies = 0
        else:
            prepared = replay.prepared
            self.move_list.set_replay_moves(prepared.move_labels, placement_plies=prepared.placement_plies,
                                            has_battle=isinstance(prepared.record, GameRecord))
            self._total_plies = replay.total_plies
        self._reset_lines()
        self.set_navigation_enabled(True)

    def clear_session(self) -> None:
        self.move_list.clear_replay_moves()
        self._total_plies = 0
        self._reset_lines()
        self.set_navigation_enabled(False)

    def _reset_lines(self) -> None:
        self._base_rows = self.move_list.count()
        self._extra_rows.clear()
        self._variation_key = None
        self._preview = None
        self._variation_labels = self._preview_labels = ()

    def set_navigation_enabled(self, enabled: bool) -> None:
        for shortcut in self._navigation_keys:
            shortcut.setEnabled(enabled)

    def show_position(self, study: AnalysisStudy, variation_active: bool, *, ending: bool) -> None:
        current = study.session.current
        preview = study.preview
        variation = study.session.variation
        key = current.record_ply, variation
        rebuild = self._variation_key != key or self._preview is not preview
        if self._variation_key != key:
            record = study.session.record
            root_phase_ply = current.record_ply
            if (record is not None and record.placement is not None
                    and study.session.variation_position_at(0).phase == "対局"):
                root_phase_ply -= PLACEMENT_PLIES
            self._variation_labels = _line_labels(variation, study.session.variation_position_at, root_phase_ply)
            self._variation_key = key
        if self._preview is not preview:
            self._preview_labels = (_line_labels(tuple(step.move for step in preview.steps), preview.position_at,
                                                 (preview.context.phase_ply or 1) - 1) if preview is not None else ())
            self._preview = preview
        if rebuild:
            self._replace_extra_rows(preview is not None)

        if preview is not None:
            mode, ply, total = "PV", study.preview_ply, len(preview.steps)
            position = preview.position_at(ply)
            confirmed = preview.context.confirmed_plies + ply
            phase_ply = confirmed if position.phase == "配置" else confirmed - PLACEMENT_PLIES
            message = preview.diagnostic.message if preview.diagnostic is not None else ""
            if not message and preview.terminal is not None:
                message = "読み筋の終端　" + ("投了" if preview.terminal == "resign" else "勝利宣言")
        else:
            mode, ply, total = ("仮手順", current.variation_ply, len(variation)) if variation_active else (
                "元棋譜", current.record_ply, self._total_plies)
            position, confirmed, phase_ply = current.position, current.confirmed_plies, current.phase_ply
            message = ""
        progress = f"{mode}{'再生' if mode == 'PV' else ''}　{ply} / {total}手\n"
        progress += f"{SIDE_NAMES[position.side_to_move]}番　{position.phase}{phase_ply}手"
        progress += f"（通算{confirmed}手）" if confirmed is not None else "（開始手数不明）"
        if isinstance(study.session.record, GameRecord) and study.session.record.placement is None:
            progress += "\n配置順未記録"
        self.position_label.setText(progress)
        self.diagnostic.setText(message)
        self.diagnostic.setVisible(bool(message))
        self.return_button.setEnabled(not ending and (preview is not None or variation_active))
        self.adopt_button.setVisible(preview is not None)
        self.adopt_button.setEnabled(not ending and preview is not None and ply > 0)
        for button in (self.first_button, self.back_button):
            button.setEnabled(not ending and ply > 0)
        for button in (self.next_button, self.last_button):
            button.setEnabled(not ending and ply < total)
        self.move_list.setEnabled(not ending)
        self.set_navigation_enabled(not ending)
        if mode == "元棋譜":
            self.move_list.select_replay_ply(ply)
        else:
            row = next((row for row, value in self._extra_rows.items() if value == (mode, ply)), None)
            if row is not None:
                with QSignalBlocker(self.move_list):
                    self.move_list.setCurrentRow(row)
                    self.move_list.scrollToItem(self.move_list.item(row))

    def _replace_extra_rows(self, previewing: bool) -> None:
        with QSignalBlocker(self.move_list):
            while self.move_list.count() > self._base_rows:
                self.move_list.takeItem(self._base_rows)
            self._extra_rows.clear()
            if self._variation_labels:
                self._add_line("仮手順", "元棋譜の起点", self._variation_labels)
            if previewing:
                self._add_line("PV", "探索開始局面", self._preview_labels)

    def _add_line(self, mode: str, root: str, labels: tuple[str, ...]) -> None:
        title = QListWidgetItem(mode if mode != "PV" else "PV再生")
        title.setFlags(Qt.ItemFlag.NoItemFlags)
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        self.move_list.addItem(title)
        for ply, label in enumerate((root, *labels)):
            self._extra_rows[self.move_list.count()] = mode, ply
            self.move_list.addItem(f"{ply}. {label}")

    def _on_row(self, row: int) -> None:
        if row in self._extra_rows:
            self.seek_requested.emit(*self._extra_rows[row])
        elif (ply := self.move_list.replay_ply_at(row)) is not None:
            self.seek_requested.emit("元棋譜", ply)
