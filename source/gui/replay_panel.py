"""Replay controls and plain-text information for a recorded game."""

from enum import Enum

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QResizeEvent, QShortcut
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

from source.gui.ui_style import dialog_spacing, readout, typography
from source.engine.search_limits import SEARCH_MODE_LABELS, SearchMode
from source.gui.move_list_widget import MoveListWidget
from source.kifu.ki2_diagnostics import Ki2AnnotationSection
from source.kifu.ki2_reader import Ki2LoadResult
from source.kifu.model import (
    PLACEMENT_PLIES, ClockSampleKind, GameRecord, RecordOutcome, RecordedResult, RecordState, SeatTimes,
)
from source.kifu.placement_file import PlacementLoadResult
from source.kifu.replay import ReplaySession, ReplaySource


_UNRECORDED = "未記録"
_SIDE = {"black": "先手", "white": "後手"}
_STATE = {
    RecordState.UNKNOWN: _UNRECORDED, RecordState.IN_PROGRESS: "対局途中",
    RecordState.INTERRUPTED: "中断", RecordState.FINISHED: "終局",
}
_OUTCOME = {
    RecordOutcome.BLACK_WIN: "先手勝ち", RecordOutcome.WHITE_WIN: "後手勝ち",
    RecordOutcome.DRAW: "引き分け", RecordOutcome.NO_OUTCOME: "勝敗なし",
}
_REASON = {
    "checkmate": "詰み", "resignation": "投了", "timeout": "時間切れ", "illegal_move": "反則手",
    "engine_error": "エンジン異常", "internal_error": "内部異常", "interrupted": "中断",
    "no_legal_move": "合法手なし", "repetition": "千日手", "perpetual_check": "連続王手",
    "mutual_perpetual_check": "双方の連続王手", "mutual_entry": "相入玉",
}
_ADJUDICATION = {
    "restart": "同じ先後で指し直し", "swap": "先後を交換して指し直し",
    "black_loses": "先手負け", "white_loses": "後手負け", "impasse": "持将棋",
}
_CLOCK_MODE = {
    "none": "時間制限なし", "main_time": "持ち時間", "byoyomi": "秒読み", "increment": "フィッシャー加算",
}
_RESAVE_REASON = {
    "unknown_metadata_version": "未対応の追加情報バージョン",
    "unknown_metadata_extras": "未解釈の追加情報",
}


def _value(value: object, unit: str = "") -> str:
    if value is None:
        return _UNRECORDED
    if isinstance(value, bool):
        return "有効" if value else "無効"
    if value == "":
        return "（空欄）"
    return f"{value}{unit}"


def _enum(value: Enum | None, labels: dict[str, str]) -> str:
    return _UNRECORDED if value is None else labels.get(value.value, value.value)


def _times(times: SeatTimes | None) -> str:
    if times is None:
        return _UNRECORDED
    return f"先手 {_value(times.black_ms, ' ms')} ／ 後手 {_value(times.white_ms, ' ms')}"


def _record_result(result: RecordedResult) -> str:
    return _STATE[result.state] if result.outcome is None else _OUTCOME[result.outcome]


def detail_text(source: ReplaySource) -> str:
    record = source.record
    result = record.result
    lines = [
        f"開始日時：{_value(record.started_at)}",
        f"棋譜全体の記録結果：{_record_result(result)}",
        f"終局理由：{_enum(result.reason, _REASON)}",
        f"裁定：{_enum(result.adjudication, _ADJUDICATION)}",
    ]
    score = result.impasse
    if score is not None:
        lines.extend((
            f"持将棋の採点：先手 {_value(score.black_points, '点')} ／ 後手 {_value(score.white_points, '点')}",
            f"基準点：{_value(score.threshold, '点')} ／ 採点：{_value(score.valid)}",
        ))
    metadata = record.metadata
    phase_search = metadata.phase_search if metadata else None
    if phase_search is not None and phase_search.preset_id is not None:
        lines.extend(("", f"対局プリセット：{phase_search.preset_id}"))
    if phase_search is not None and (opening := phase_search.prescribed_opening) is not None:
        plan = " ".join(move.to_move().to_usi() for move in opening.moves)
        committed = (f"確定{min(record.placement.plies, opening.plies)}/{opening.plies}手"
                     if record.placement is not None else "確定状況未記録")
        lines.append(f"指定配置（開始時の予定・{committed}）：{plan}")
    for side, seat, player in (("black", "先手", record.black), ("white", "後手", record.white)):
        kind = _enum(player.kind, {"human": "人間", "ai": "AI"})
        lines.extend(("", f"{seat}：{_value(player.name)}", f"対局者の種類：{kind}"))
        engine = player.engine
        if engine is None:
            lines.append(f"エンジン情報：{_UNRECORDED}")
        else:
            lines.extend((f"エンジン名：{_value(engine.name)}", f"作者：{_value(engine.author)}",
                          f"バージョン：{_value(engine.version)}"))
        search = player.search
        phases = getattr(phase_search, side) if phase_search is not None else None
        if phases is not None:
            for label, settings in (("配置", phases.placement), ("通常対局", phases.match)):
                value = SEARCH_MODE_LABELS[settings.mode]
                if settings.mode is not SearchMode.CLOCK:
                    unit = " ms" if settings.mode is SearchMode.MOVETIME else ""
                    value += f" {_value(settings.value, unit)}"
                lines.append(f"{label}の実効探索設定：{value}")
                if settings.response_limit_ms is not None:
                    lines.append(f"{label}の応答監視上限：{settings.response_limit_ms} ms")
        elif search is None:
            lines.append(f"探索条件：{_UNRECORDED}")
        else:
            lines.append(f"探索方式：{SEARCH_MODE_LABELS[search.mode]}")
            if search.mode is not SearchMode.CLOCK:
                unit = " ms" if search.mode is SearchMode.MOVETIME else ""
                lines.append(f"探索値：{_value(search.value, unit)}")
            lines.append(f"応答監視上限：{_value(search.response_limit_ms, ' ms')}")
    clock = metadata.clock_settings if metadata else None
    sample = metadata.clock_snapshot if metadata else None
    end = metadata.end_settings if metadata else None
    lines.extend(("", "時計（棋譜の記録）"))
    if clock is None:
        lines.append(f"開始時の時計設定：{_UNRECORDED}")
    else:
        lines.extend((
            f"開始時の時計方式：{_enum(clock.mode, _CLOCK_MODE)}",
            f"初期持ち時間：{_times(clock.main)}",
            f"秒読み：{_times(clock.byoyomi)}",
            f"加算：{_times(clock.increment)}",
            f"時間切れ負け：{_value(clock.lose_on_time)}",
        ))
    save = sample if sample is not None and sample.kind is ClockSampleKind.SAVE else None
    finish = sample if sample is not None and sample.kind is ClockSampleKind.END else None
    visible = _UNRECORDED
    if save is not None and save.visible_side is not None:
        visible = f"{_SIDE[save.visible_side]} {_value(save.visible_remaining_ms, ' ms')}"
    lines.extend((
        f"保存時の確定残高：{_times(save.committed if save else None)}",
        f"保存時の表示残高：{visible}",
        f"終局時の確定残高：{_times(finish.committed if finish else None)}",
        "各手の消費時間：未記録",
        "",
        "終局条件",
    ))
    if end is None:
        lines.append(_UNRECORDED)
    else:
        lines.extend((
            f"千日手の裁定：{_enum(end.repetition_adjudication, _ADJUDICATION)}",
            f"相入玉：{_value(end.mutual_entry_enabled)}",
            f"相入玉の継続手数：{_value(end.mutual_entry_plies, '手')}",
            f"相入玉の裁定：{_enum(end.mutual_entry_adjudication, _ADJUDICATION)}",
            f"持将棋の点数判定：{_value(end.impasse_scoring_enabled)}",
            f"持将棋の基準点：{_value(end.impasse_threshold, '点')}",
            f"自動指し直し：{_value(end.automatic_restart)}",
            f"指し直し上限：{_value(end.restart_limit, '回')}",
        ))
    if isinstance(source, Ki2LoadResult):
        _add_file_details(lines, source)
    elif isinstance(source, PlacementLoadResult) and source.file_source is not None:
        lines.extend(("", f"読込元：{source.file_source.path.name}"))
    return "\n".join(lines)


def _add_file_details(lines: list[str], source: Ki2LoadResult) -> None:
    facts = source.facts
    mate = ("詰み、" + _OUTCOME[facts.checkmate_winner] if facts.checkmate_winner is not None
            else "合法手なし（王手なし）" if facts.stalemate else "詰み・合法手なしの検出なし")
    lines.extend(("", f"読み込み時に確認した最終盤面：{mate}"))
    if source.file_source is not None:
        lines.append(f"読込元：{source.file_source.path.name}")
    lines.extend(("", "読込警告"))
    lines.extend(f"{warning.location.line}行：{warning.detail}" for warning in source.warnings)
    if not source.warnings:
        lines.append("なし")
    if source.resave_restrictions:
        reasons = "、".join(_RESAVE_REASON.get(restriction.value, restriction.value)
                          for restriction in source.resave_restrictions)
        lines.append(f"再保存制限あり：{reasons}")
    else:
        lines.append("再保存制限なし")
    if source.metadata_source is not None:
        lines.extend(("", f"追加情報の原文（{source.metadata_source.location.line}行）", source.metadata_source.text))
    if source.annotations:
        lines.extend(("", "コメント・未知ヘッダー"))
        for note in source.annotations:
            anchor = note.anchor
            where = "位置不明"
            if anchor is not None:
                if anchor.section is Ki2AnnotationSection.MOVES:
                    where = f"{anchor.after_ply}手目の後"
                elif anchor.section is Ki2AnnotationSection.RESULT:
                    where = "結果行の後"
                else:
                    where = "ヘッダー" if anchor.after_header is None else f"ヘッダー・{anchor.after_header}の後"
            lines.extend((f"{note.location.line}行（{where}）", note.text))


class ReplayPanel(QWidget):
    MOVE_LIST_MIN_HEIGHT = 72
    seek_requested = Signal(int)
    return_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._player_names = ""
        self._source: ReplaySource | None = None
        self._ply = self._total_plies = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        header = QHBoxLayout()
        self.names_label = QLabel()
        self.names_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.names_label, 1)
        self.analysis_button = QPushButton("棋譜解析")
        header.addWidget(self.analysis_button)
        layout.addLayout(header)
        self.turn_label = QLabel()
        self.result_label = QLabel()
        typography(self.turn_label, bold=True)
        typography(self.names_label, 13)
        self.names_label.setTextFormat(Qt.TextFormat.PlainText)
        for label in (self.turn_label, self.result_label):
            label.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(label)
        buttons = QGridLayout()
        buttons.setSpacing(4)
        layout.addLayout(buttons)
        self.first_button = QPushButton("初期局面")
        self.back_button = QPushButton("1手戻る")
        self.next_button = QPushButton("1手進む")
        self.last_button = QPushButton("最終局面")
        self.return_button = QPushButton("対局画面へ")
        self.detail_button = QPushButton("対局情報…")
        self.back_button.setToolTip("1手戻る（←）")
        self.next_button.setToolTip("1手進む（→）")
        for index, button in enumerate((self.first_button, self.last_button, self.back_button,
                                       self.next_button, self.return_button, self.detail_button)):
            buttons.addWidget(button, index // 2, index % 2)
        self.move_list = MoveListWidget(follow_selection_on_resize=True)
        self.move_list.setUniformItemSizes(True)
        self.move_list.setMinimumHeight(self.MOVE_LIST_MIN_HEIGHT)
        layout.addWidget(self.move_list, 1)

        self.move_list.currentRowChanged.connect(self._seek_from_row)
        self.first_button.clicked.connect(lambda: self.seek_requested.emit(0))
        self.back_button.clicked.connect(lambda: self._step(-1))
        self.next_button.clicked.connect(lambda: self._step(1))
        self.last_button.clicked.connect(lambda: self.seek_requested.emit(self._total_plies))
        self.return_button.clicked.connect(self.return_requested)
        self.detail_button.clicked.connect(self._show_details)
        self._navigation_keys = []
        for key, delta in ((Qt.Key.Key_Left, -1), (Qt.Key.Key_Right, 1)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setEnabled(False)
            shortcut.activated.connect(lambda step=delta: self._step(step))
            self._navigation_keys.append(shortcut)

    def _seek_from_row(self, row: int) -> None:
        ply = self.move_list.replay_ply_at(row)
        if ply is not None:
            self.seek_requested.emit(ply)

    def _step(self, delta: int) -> None:
        self.seek_requested.emit(self._ply + delta)

    def set_navigation_enabled(self, enabled: bool) -> None:
        for shortcut in self._navigation_keys:
            shortcut.setEnabled(enabled)

    def show_record(self, session: ReplaySession) -> None:
        self._source = session.prepared.source
        record = self._source.record
        names = f"先手 {_value(record.black.name)} ／ 後手 {_value(record.white.name)}"
        self._player_names = " ".join(names.split())
        self._update_names()
        self.result_label.setText(f"記録結果：{_record_result(record.result)}")
        self.move_list.set_replay_moves(session.prepared.move_labels, placement_plies=session.prepared.placement_plies,
                                        has_battle=isinstance(record, GameRecord))
        self.set_navigation_enabled(True)

    def show_ply(self, session: ReplaySession) -> None:
        ply, total = session.ply, session.total_plies
        self._ply, self._total_plies = ply, total
        placement_plies = session.prepared.placement_plies
        if placement_plies is None:
            progress = f"対局 {ply} / {total}手\n配置順未記録"
        elif session.phase == "配置":
            progress = f"通算 {ply} / {total}手\n配置 {session.phase_ply} / {PLACEMENT_PLIES}手"
        elif session.phase_ply == 0:
            progress = f"通算 {ply} / {total}手\n配置完了・対局0手"
        else:
            progress = f"通算 {ply} / {total}手\n対局 {session.phase_ply} / {total - placement_plies}手"
        side = session.frame.side_to_move
        marker = "▲" if side == "black" else "△"
        self.turn_label.setText(f"{marker} {_SIDE[side]}番　{progress}")
        result = _record_result(session.prepared.record.result)
        self.result_label.setText(f"{'最終局面' if ply == total else '閲覧中'}　記録結果：{result}")
        for button in (self.first_button, self.back_button):
            button.setEnabled(ply > 0)
        for button in (self.next_button, self.last_button):
            button.setEnabled(ply < total)
        self.move_list.select_replay_ply(ply)

    def clear_record(self) -> None:
        self._source = None
        self._player_names = ""
        self.names_label.clear()
        self.turn_label.clear()
        self.result_label.clear()
        self.move_list.clear_replay_moves()
        self.set_navigation_enabled(False)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_names()

    def _update_names(self) -> None:
        self.names_label.setToolTip(self._player_names)
        text = self.names_label.fontMetrics().elidedText(
            self._player_names, Qt.TextElideMode.ElideRight, self.names_label.width(),
        )
        self.names_label.setText(text)

    def _show_details(self) -> None:
        if self._source is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("対局情報")
        dialog.resize(560, 480)
        layout = QVBoxLayout(dialog)
        dialog_spacing(layout)
        details = QPlainTextEdit(dialog)
        readout(details)
        details.setPlainText(detail_text(self._source))
        layout.addWidget(details)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        close.button(QDialogButtonBox.StandardButton.Close).setText("閉じる")
        close.rejected.connect(dialog.reject)
        layout.addWidget(close)
        dialog.exec()
        dialog.deleteLater()
