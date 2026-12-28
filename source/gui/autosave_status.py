from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout

from source.gui.ui_style import dialog_spacing, readout
from source.gui.kifu_dialogs import KifuDialogs
from source.gui.kifu_save_manager import AUTOSAVE_LIMIT

if TYPE_CHECKING:
    from source.gui.main_window import MainWindow


class AutosaveDetailsDialog(QDialog):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__(window)
        self.window = window
        self.saves = window.file_actions.saves
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("棋譜自動保存の詳細")
        self.resize(670, 380)
        layout = QVBoxLayout(self)
        dialog_spacing(layout)
        self.text = QPlainTextEdit()
        readout(self.text)
        self.text.setAccessibleName("棋譜自動保存の履歴")
        layout.addWidget(self.text)
        self.failed_games = QComboBox()
        self.failed_games.setAccessibleName("再試行する対局")
        self.failed_games.currentTextChanged.connect(self.failed_games.setToolTip)
        layout.addWidget(self.failed_games)
        buttons = QHBoxLayout()
        self.retry_button = QPushButton("保存先を選んで再試行…")
        self.retry_button.clicked.connect(self._retry)
        self.failed_games.currentIndexChanged.connect(self._refresh_retry_enabled)
        self.manual_retry = QPushButton("手動保存をやり直す…")
        self.manual_retry.clicked.connect(window.file_actions.retry_exit_save)
        self.leave = QPushButton("未保存を承認して終了…")
        self.leave.clicked.connect(window.close)
        back = QPushButton("閉じる")
        back.clicked.connect(self.close)
        for button in (self.retry_button, self.manual_retry, self.leave, back):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.saves.changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        window, saves = self.window, self.saves
        lines = [window.autosave_status.text()]
        if window.controller.autosave_settings.directory:
            lines.append(f"現在局の保存先 {window.controller.autosave_settings.directory}")
        if saves.latest:
            game, path = saves.latest
            lines.extend((f"最新の保存 {game}", str(path)))
        lines.append(f"受付 {saves.accepted}・成功 {saves.succeeded}・最終失敗 {saves.failed}"
                     f"・未受付 {saves.unaccepted}・取消 {saves.cancelled}・再試行 {saves.retries}")
        if window.file_actions.exit_failed_plan is not None:
            lines.append(f"終了時の手動保存に失敗しました。\n{window.file_actions.exit_failed_plan.destination}")
        lines.extend(reversed(saves.history))
        self.text.setPlainText("\n\n".join(lines))

        previous = self.failed_games.currentData()
        self.failed_games.clear()
        for key, job in reversed(saves.retryable.items()):
            self.failed_games.addItem(job.label, key)
        index = self._game_index(previous)
        if index >= 0:
            self.failed_games.setCurrentIndex(index)
        self._refresh_retry_enabled()
        self.manual_retry.setVisible(window.file_actions.exit_failed_plan is not None)
        self.manual_retry.setEnabled(window.file_actions.saving is None)
        self.leave.setVisible(window.exit_save_review)

    def select_game(self, key: tuple[int, int]) -> None:
        self.failed_games.setCurrentIndex(self._game_index(key))

    def _game_index(self, key: tuple[int, int] | None) -> int:
        # QtのfindDataはPythonのタプルを値で比較しない。
        return next((i for i in range(self.failed_games.count()) if self.failed_games.itemData(i) == key), -1)

    def _refresh_retry_enabled(self) -> None:
        self.retry_button.setEnabled(self.failed_games.currentData() in self.saves.retryable
                                     and self.saves.normal_count < AUTOSAVE_LIMIT)

    def _retry(self) -> None:
        key = self.failed_games.currentData()
        job = self.saves.retryable.get(key)
        if job is None:
            return
        directory = KifuDialogs(self).choose_directory("棋譜の再保存先", job.directory)
        if directory and not self.saves.retry(key, directory):
            self.refresh()
