from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont, QTextOption
from PySide6.QtWidgets import (
    QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout,
)

from source.controller.game_result import GameResult
from source.controller.match_controller import EndReason, MatchOutcome


_OUTCOME_TEXT = {
    MatchOutcome.BLACK_WIN: "先手の勝ち",
    MatchOutcome.WHITE_WIN: "後手の勝ち",
    MatchOutcome.DRAW: "引き分け",
    MatchOutcome.NO_OUTCOME: "勝敗なし",
}
_REASON_TEXT = {
    EndReason.CHECKMATE: "詰み",
    EndReason.RESIGNATION: "投了",
    EndReason.TIMEOUT: "時間切れ",
    EndReason.ILLEGAL_MOVE: "不正着手・反則負け",
    EndReason.REPETITION: "千日手",
    EndReason.PERPETUAL_CHECK: "連続王手の千日手・反則負け",
    EndReason.MUTUAL_PERPETUAL_CHECK: "双方が連続王手のため裁定不能",
    EndReason.MUTUAL_ENTRY: "相入玉",
    EndReason.NO_LEGAL_MOVE: "王手されていない手番側に合法手がなく裁定不能",
    EndReason.ENGINE_ERROR: "エンジン異常",
    EndReason.INTERNAL_ERROR: "内部処理エラー",
    EndReason.INTERRUPTED: "対局中断",
}
_END_HEADINGS = {
    EndReason.INTERRUPTED: "対局中断",
    EndReason.ENGINE_ERROR: "エンジン異常で終了",
    EndReason.INTERNAL_ERROR: "内部処理エラーで終了",
}
_SIDE_TEXT = {"black": "先手", "white": "後手"}


class GameResultDialog(QDialog):
    replay_requested = Signal(object)
    undo_requested = Signal(object)
    new_game_requested = Signal(object)
    save_details_requested = Signal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("対局結果")
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.result_key: tuple[int, int] | None = None

        layout = QVBoxLayout(self)
        self.outcome_label = QLabel(self)
        self.outcome_label.setTextFormat(Qt.TextFormat.PlainText)
        self.outcome_label.setWordWrap(True)
        font = QFont(self.outcome_label.font())
        font.setPointSize(17)
        font.setBold(True)
        self.outcome_label.setFont(font)
        layout.addWidget(self.outcome_label)

        self.details = QPlainTextEdit(self)
        self.details.setReadOnly(True)
        self.details.setFrameShape(QFrame.Shape.NoFrame)
        self.details.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.details.setTabChangesFocus(True)
        self.details.setAccessibleName("対局結果の詳細")
        layout.addWidget(self.details, stretch=1)

        save_row = QHBoxLayout()
        self.autosave_label = QLabel()
        self.autosave_label.setTextFormat(Qt.TextFormat.PlainText)
        self.autosave_label.setWordWrap(True)
        self.autosave_details_button = QPushButton("自動保存の詳細…", self)
        self.autosave_details_button.setAutoDefault(False)
        self.autosave_details_button.clicked.connect(lambda: self.save_details_requested.emit(self.result_key))
        self.autosave_details_button.hide()
        save_row.addWidget(self.autosave_label, stretch=1)
        save_row.addWidget(self.autosave_details_button)
        layout.addLayout(save_row)

        self.replay_unavailable_label = QLabel()
        self.replay_unavailable_label.setTextFormat(Qt.TextFormat.PlainText)
        self.replay_unavailable_label.setWordWrap(True)
        self.replay_unavailable_label.hide()
        layout.addWidget(self.replay_unavailable_label)

        buttons = QGridLayout()
        self.replay_button = QPushButton("棋譜を振り返る", self)
        self.undo_button = QPushButton("1手戻して再開", self)
        self.new_game_button = QPushButton("新規対局…", self)
        self.close_button = QPushButton("閉じる", self)
        for index, button in enumerate((self.replay_button, self.undo_button,
                                        self.new_game_button, self.close_button)):
            button.setAutoDefault(False)
            buttons.addWidget(button, index // 2, index % 2)
        for button in (self.replay_button, self.undo_button, self.new_game_button):
            button.setEnabled(False)
        self.replay_button.clicked.connect(lambda: self.replay_requested.emit(self.result_key))
        self.undo_button.clicked.connect(lambda: self.undo_requested.emit(self.result_key))
        self.new_game_button.clicked.connect(lambda: self.new_game_requested.emit(self.result_key))
        self.close_button.setDefault(True)
        self.close_button.clicked.connect(self.reject)
        layout.addLayout(buttons)
        self.resize(420, 260)

    def set_game_result(self, game: GameResult) -> None:
        self.result_key = game.key
        result = game.result
        self.outcome_label.setText(_END_HEADINGS.get(result.reason, _OUTCOME_TEXT[result.outcome]))
        reason = _REASON_TEXT[result.reason]
        if result.side in _SIDE_TEXT and result.reason != EndReason.CHECKMATE:
            reason = f"{reason}（{_SIDE_TEXT[result.side]}）"

        if not game.placement_complete:
            plies = f"配置{game.placement_plies}手（未完了）"
        elif game.battle_plies is None:
            plies = "配置・通常対局の手数を取得できません。"
        else:
            plies = f"通常対局{game.battle_plies}手／配置{game.placement_plies}手"

        lines = [reason, f"先手  {game.black_name or '（名前未設定）'}",
                 f"後手  {game.white_name or '（名前未設定）'}", plies]
        if result.adjudication is not None:
            lines.append(f"裁定設定  {result.adjudication.value}")
        if (decision := result.impasse) is not None:
            if decision.invalid_reason is not None:
                lines.append(f"持将棋の裁定不能  {decision.invalid_reason}")
            elif decision.points is not None:
                lines.append(f"持将棋  先手{decision.points.black}点／後手{decision.points.white}点"
                             f"（基準{decision.threshold}点）")
        if result.detail and result.reason != EndReason.INTERRUPTED:
            lines.append(result.detail)

        self.details.setPlainText("\n".join(lines))
        self.undo_button.setText(f"{game.undo_plies}手戻して再開")

    def clear_result(self) -> None:
        self.result_key = None
        self.outcome_label.clear()
        self.details.clear()
        self.autosave_label.clear()
        self.autosave_details_button.hide()
        self.replay_unavailable_label.hide()

    def set_actions(self, *, replay_unavailable: str | None, undo_unavailable: str | None,
                    available: bool) -> None:
        self.replay_button.setEnabled(available and replay_unavailable is None)
        self.undo_button.setEnabled(available and undo_unavailable is None)
        self.new_game_button.setEnabled(available)
        self.replay_unavailable_label.setText(replay_unavailable or "")
        self.replay_unavailable_label.setVisible(bool(replay_unavailable))
        self.undo_button.setToolTip(undo_unavailable or "")

    def set_autosave_status(self, text: str, *, can_open_details: bool, failed: bool) -> None:
        self.autosave_label.setText(f"棋譜の自動保存　{text}")
        self.autosave_details_button.setVisible(failed)
        self.autosave_details_button.setEnabled(can_open_details)
