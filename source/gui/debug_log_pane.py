from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from source.gui.ui_style import ElidedLabel, readout, typography
from source.debug_log import PAUSE_EVENT_LABELS, PHASE_LABELS, LogContext, LogEntry, LogKind, LogSeat, TurnKey


SEAT_LABELS = {LogSeat.BLACK: "先手", LogSeat.WHITE: "後手", LogSeat.SYSTEM: "システム"}
_SYMBOLS = {LogSeat.BLACK: "▲", LogSeat.WHITE: "△"}
_EVENT_LABELS = {
    LogKind.ACCEPTED: "合法受理",
    LogKind.WAITING: "着手反映待機",
    LogKind.COMMITTED: "着手確定",
    LogKind.CANCELLED: "取消",
    LogKind.ERROR: "異常",
    **PAUSE_EVENT_LABELS,
}


def engine_label(context: LogContext) -> str:
    engine = context.engine
    if engine is None:
        return ""
    return " ".join((engine.name or engine.executable).replace("\x00", "�").split())


def search_heading(context: LogContext, details: bool) -> str:
    seat = f"{_SYMBOLS.get(context.seat, '')} {SEAT_LABELS[context.seat]}"
    if context.seat_ply is not None:
        seat += f" 第{context.seat_ply}手"
    phase = PHASE_LABELS.get(context.phase, "手数不明")
    if context.phase_ply is not None:
        phase += f"{context.phase_ply}手目"
    if context.target_ply is not None:
        phase += f"／通算{context.target_ply}手目"
    parts = [seat, phase]
    if engine := engine_label(context):
        parts.append(engine)
    if details:
        generation = context.engine.generation if context.engine is not None else None
        parts.append(f"シリーズ {context.series_id}・対局 {context.match_id}・探索 {context.search_id}・"
                     f"手番ID {context.turn_id}・局面 {context.revision}・待った世代 {context.undo_generation}・"
                     f"起動世代 {generation}")
    return "━━  " + " ｜ ".join(parts) + "  ━━"


@dataclass(frozen=True, slots=True)
class _DocumentRow:
    context: LogContext
    sequence: int
    size: int


class DebugLogPane(QWidget):
    PAGE_ROWS = 2_000
    PAGE_BYTES = 512 * 1024
    page_requested = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.seat: LogSeat | None = None
        self.turn: TurnKey | None = None
        self.cutoff: int | None = None
        self.page = 0
        self.page_token: tuple | None = None
        self.search_seen = False
        self.last_sequence = 0
        self._saved_scroll: tuple[int, int] | None = None
        self._updating = False
        self._rows: deque[_DocumentRow] = deque()
        self._bytes = 0

        self.title = ElidedLabel()
        typography(self.title, 14, bold=True)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title.setMinimumWidth(100)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.note = QLabel()
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        self.search_combo = QComboBox()
        self.search_combo.setAccessibleName("本文を表示する探索")
        self.search_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.search_combo.setMinimumContentsLength(16)
        self.search_combo.hide()
        self.previous_page = QPushButton("前のページ")
        self.next_page = QPushButton("次のページ")
        head = QHBoxLayout()
        head.addWidget(self.title, 1)
        head.addWidget(self.search_combo, 1)
        head.addWidget(self.previous_page)
        head.addWidget(self.next_page)
        self.set_page_controls(1)

        self.editor = QPlainTextEdit()
        readout(self.editor, log=True)
        self.editor.setUndoRedoEnabled(False)
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.viewport().installEventFilter(self)
        self.editor.verticalScrollBar().actionTriggered.connect(self._pause)
        self.editor.verticalScrollBar().valueChanged.connect(self._update_title)
        self.previous_page.clicked.connect(lambda: self.page_requested.emit(-1))
        self.next_page.clicked.connect(lambda: self.page_requested.emit(1))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(head)
        layout.addWidget(self.editor, 1)
        layout.addWidget(self.note)

    @property
    def row_count(self) -> int:
        return len(self._rows)

    @property
    def displayed_bytes(self) -> int:
        return self._bytes

    def has_evicted_rows(self, is_retained) -> bool:
        return any(not is_retained(row.sequence) for row in self._rows)

    def showing_latest(self) -> bool:
        return self.turn is None and self.cutoff is None

    def go_live(self) -> None:
        self.turn = None
        self.cutoff = None
        self.page = 0
        self.page_token = None
        self.search_seen = False
        self.set_search_choices([])
        self._saved_scroll = None

    def set_search_choices(self, choices: list[tuple[str, tuple]]) -> None:
        combo = self.search_combo
        current = combo.currentData()
        wanted = [("探索を選択…", None), *choices] if choices else []
        if wanted != [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]:
            with QSignalBlocker(combo):
                combo.clear()
                for text, key in wanted:
                    combo.addItem(text, key)
                combo.setCurrentIndex(max(0, combo.findData(current)))
        combo.setVisible(bool(choices))
        combo.setToolTip(combo.currentText())

    def configure(self, seat: LogSeat | None, wrap: bool) -> None:
        self.seat = seat
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth if wrap else QPlainTextEdit.LineWrapMode.NoWrap)
        self._update_title()

    def set_page_controls(self, count: int) -> None:
        self.previous_page.setVisible(count > 1)
        self.next_page.setVisible(count > 1)
        self.previous_page.setEnabled(self.page > 0)
        self.next_page.setEnabled(self.page + 1 < count)

    def _pause(self) -> None:
        if not self._updating and self.showing_latest() and self.last_sequence:
            self.cutoff = self.last_sequence
            self.note.setText("過去ログを表示中。最新へ戻るには「最新へ」を押してください。")

    def eventFilter(self, watched, event) -> bool:
        if (watched is self.editor.viewport() and event.type() == QEvent.Type.Wheel
                and not event.angleDelta().x() and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                and self.editor.verticalScrollBar().maximum()):
            self._pause()
        return super().eventFilter(watched, event)

    def _update_title(self) -> None:
        if self._updating:
            return
        title = SEAT_LABELS[self.seat] if self.seat is not None else "全体時系列"
        if self._rows:
            first = min(max(self.editor.firstVisibleBlock().blockNumber(), 0), len(self._rows) - 1)
            context = self._rows[first].context
            if engine := engine_label(context):
                title += f"  ｜  {engine}"
        if title != self.title.text():
            self.title.setText(title)
        self.title.setToolTip(title + "\nエンジン名は表示位置のログに記録された識別情報です。")

    def release_document(self) -> None:
        self._updating = True
        self.editor.clear()
        self._rows.clear()
        self._bytes = 0
        self._updating = False
        self.page_token = None
        self.note.clear()
        self._update_title()

    def save_scroll(self) -> None:
        if not self.showing_latest():
            self._saved_scroll = (self.editor.horizontalScrollBar().value(), self.editor.verticalScrollBar().value())

    def restore_scroll(self) -> None:
        if self._saved_scroll is not None:
            horizontal, vertical = self._saved_scroll
            self.editor.horizontalScrollBar().setValue(horizontal)
            self.editor.verticalScrollBar().setValue(vertical)
            self._saved_scroll = None

    def render(self, entries, *, reset: bool, details: bool, follow: bool) -> None:
        scrollbar = self.editor.verticalScrollBar()
        old_vertical = scrollbar.value()
        horizontal = self.editor.horizontalScrollBar()
        old_horizontal = horizontal.value()
        old_rows = 0 if reset else len(self._rows)
        previous = None if reset or not self._rows else self._rows[-1].context.search_key
        old_anchor = None
        if reset and not follow and self._rows:
            first = min(max(self.editor.firstVisibleBlock().blockNumber(), 0), len(self._rows) - 1)
            old_anchor = self._rows[first].sequence
        if reset:
            self._rows.clear()
            self._bytes = 0
            self.last_sequence = 0

        texts: deque[str] = deque()
        removed_blocks = 0
        for entry in entries:
            search = entry.context.search_key
            lines = []
            if search is not None and search != previous:
                lines.append(search_heading(entry.context, details))
            previous = search
            lines.append(self._line(entry))
            for line in lines:
                size = len(line.encode("utf-8", errors="replace")) + 1
                self._rows.append(_DocumentRow(entry.context, entry.sequence, size))
                texts.append(line)
                self._bytes += size
                while len(self._rows) > self.PAGE_ROWS or self._bytes > self.PAGE_BYTES:
                    self._bytes -= self._rows.popleft().size
                    if removed_blocks < old_rows:
                        removed_blocks += 1
                    else:
                        texts.popleft()
            self.last_sequence = entry.sequence
        if not reset and not texts:
            return

        self._updating = True
        try:
            if reset:
                self.editor.setPlainText("\n".join(texts))
            else:
                self._append_text(texts, removed_blocks, old_rows)
            horizontal.setValue(old_horizontal)
            position = max(0, old_vertical - removed_blocks)
            if old_anchor is not None:
                position = next((index for index, row in enumerate(self._rows) if row.sequence == old_anchor), position)
            scrollbar.setValue(scrollbar.maximum() if follow else position)
        finally:
            self._updating = False
        self._update_title()

    def _append_text(self, texts: deque[str], removed_blocks: int, old_rows: int) -> None:
        cursor = QTextCursor(self.editor.document())
        cursor.beginEditBlock()
        if removed_blocks:
            cursor.movePosition(QTextCursor.MoveOperation.NextBlock, QTextCursor.MoveMode.KeepAnchor, removed_blocks)
            if removed_blocks == old_rows:
                cursor.select(QTextCursor.SelectionType.Document)
            cursor.removeSelectedText()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if old_rows > removed_blocks:
            cursor.insertBlock()
        cursor.insertText("\n".join(texts))
        cursor.endEditBlock()

    def _line(self, entry: LogEntry) -> str:
        side = f"[{SEAT_LABELS[entry.context.seat]}] " if self.seat is None else ""
        direction = f"{entry.direction.value} " if entry.direction.value else ""
        event = _EVENT_LABELS.get(entry.kind)
        text = f"{event} {entry.text}" if event and event != entry.text else entry.text
        return f"{side}{direction}{text}"
