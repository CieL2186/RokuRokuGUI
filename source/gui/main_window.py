from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent, QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


from source.controller.game_controller import GameController
from source.gui.board_display_group import BoardDisplayGroup
from source.gui.move_list_widget import MoveListWidget
from source.gui.match_setting_dialog import MatchSettingDialog
from source.gui.debug_window import DebugWindow


class MainWindow(QMainWindow):
    """アプリ全体のメインウィンドウを管理する。"""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("66将棋GUI")
        self.resize(1120, 720)

        self.board_display_group = BoardDisplayGroup()
        self.board_widget = self.board_display_group.board_widget
        self.white_hand_stand = self.board_display_group.white_hand_stand
        self.black_hand_stand = self.board_display_group.black_hand_stand

        self.status_label = QLabel("状態: 対局を開始してください。")
        self.turn_label = QLabel("手番: 未設定")
        self.phase_label = QLabel("フェーズ: 未設定")

        self.status_label.setWordWrap(True)
        self.status_label.setFixedHeight(60)
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.clock_label = QLabel("先手: --:-- / 後手: --:--")

        self.move_list_widget = MoveListWidget()
        self.move_list_widget.setMinimumHeight(100)

        self.undo_button = QPushButton("1手戻す")

        self.match_setting_dialog = MatchSettingDialog(self)

        self._promotion_square: str | None = None

        self._setup_ui()
        self._setup_promotion_widget()
        self.board_display_group.geometry_changed.connect(self._reposition_promotion_widget)

        self.debug_window = DebugWindow()
        self._setup_menu()

        self.clock_timer = QTimer(self)
        self.clock_timer.timeout.connect(self._update_clock_label)
        self.clock_timer.start(200)
        self._close_retry = QTimer(self)
        self._close_retry.setSingleShot(True)
        self._close_retry.timeout.connect(self.close)

        self.controller = GameController(
            board_widget=self.board_widget,
            move_list_widget=self.move_list_widget,
            status_callback=self._set_status,
            turn_callback=self._set_turn,
            phase_callback=self._set_phase,
            hands_callback=self.board_display_group.set_hands,
            hand_selection_callback=self._update_hand_selection,
            promotion_request_callback=self._show_promotion_buttons,
            promotion_clear_callback=self._hide_promotion_buttons,
            debug_log_callback=self.debug_window.append_log,
            confirm_rematch=self._confirm_rematch,
            turn_side_callback=self.board_display_group.set_turn_side,
        )

        self._connect_signals()
        self.interrupt_match_action.triggered.connect(self.controller.interrupt_match)

    def _setup_menu(self) -> None:
        menu_bar = self.menuBar()

        self.match_action = menu_bar.addAction("対局(&G)")
        self.match_action.triggered.connect(self._on_match_clicked)

        self.interrupt_match_action = menu_bar.addAction("対局中断")
        self.interrupt_match_action.setEnabled(False)
        self.resign_action = menu_bar.addAction("投了…")
        self.resign_action.setEnabled(False)
        self.resign_action.triggered.connect(self._on_resign_clicked)

        view_menu = menu_bar.addMenu("表示(&V)")

        self.debug_action = view_menu.addAction("デバッグウィンドウ(&D)")
        self.debug_action.triggered.connect(self._show_debug_window)

        self.flip_board_action = view_menu.addAction("手番表示反転(&F)")
        self.flip_board_action.setCheckable(True)
        self.flip_board_action.toggled.connect(self._on_flip_board_toggled)

    def _setup_ui(self) -> None:
        central_widget = QWidget()
        self.setCentralWidget(central_widget)

        root_layout = QHBoxLayout()
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(10)
        central_widget.setLayout(root_layout)

        right_panel = QWidget()
        right_panel.setFixedWidth(230)

        self.right_layout = QVBoxLayout()
        self.right_layout.setContentsMargins(0, 0, 0, 0)
        self.right_layout.setSpacing(6)
        right_panel.setLayout(self.right_layout)

        self.right_layout.addWidget(self.status_label)
        self.right_layout.addWidget(self.turn_label)
        self.right_layout.addWidget(self.phase_label)
        self.right_layout.addWidget(self.clock_label)
        self.right_layout.addWidget(self.undo_button)
        self.right_layout.addWidget(QLabel("棋譜"))
        self.right_layout.addWidget(self.move_list_widget, stretch=1)

        root_layout.addWidget(self.board_display_group, stretch=1)
        root_layout.addWidget(right_panel, stretch=0)

    def _setup_promotion_widget(self) -> None:
        self.promotion_widget = QFrame(self.board_widget)
        self.promotion_widget.setObjectName("promotionWidget")

        self.promote_button = QPushButton("成", self.promotion_widget)
        self.no_promote_button = QPushButton("不成", self.promotion_widget)

        layout = QHBoxLayout()
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(4)
        for button in (self.promote_button, self.no_promote_button):
            button.setMinimumSize(34, 32)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            layout.addWidget(button, stretch=1)
        self.promotion_widget.setLayout(layout)

        self.promotion_widget.setStyleSheet(
            """
            QFrame#promotionWidget {
                background-color: rgba(255, 255, 255, 230);
                border: 1px solid #6b4a20;
                border-radius: 4px;
            }

            QFrame#promotionWidget QPushButton {
                color: #111111;
                background-color: #f0d49a;
                border: 1px solid #7a4a20;
                border-radius: 4px;
                padding: 0px;
                margin: 0px;
                font-weight: bold;
            }

            QFrame#promotionWidget QPushButton:hover {
                background-color: #f7e3b4;
            }

            QFrame#promotionWidget QPushButton:pressed {
                background-color: #d8b873;
            }
            """
        )

        self.promotion_widget.hide()

    def _connect_signals(self) -> None:
        self.undo_button.clicked.connect(self._on_undo_clicked)

        self.promote_button.clicked.connect(
            lambda: self.controller.handle_promotion_choice(True)
        )
        self.no_promote_button.clicked.connect(
            lambda: self.controller.handle_promotion_choice(False)
        )

        self.black_hand_stand.hand_piece_clicked.connect(self.controller.select_hand_piece)
        self.white_hand_stand.hand_piece_clicked.connect(self.controller.select_hand_piece)

        self.black_hand_stand.hand_cancel_requested.connect(self.controller.cancel_hand_selection)
        self.white_hand_stand.hand_cancel_requested.connect(self.controller.cancel_hand_selection)

    def _update_clock_label(self) -> None:
        self.controller.check_timeout()
        self.clock_label.setText(self.controller.get_clock_display_text())

    def _on_undo_clicked(self) -> None:
        self.controller.undo_move()

    def _set_status(self, text: str) -> None:
        full_text = f"状態: {text}"
        self.status_label.setText(full_text)
        self.status_label.setToolTip(full_text)
        controller = getattr(self, "controller", None)
        pending = controller is not None and controller.rematch_pending
        self.interrupt_match_action.setText("指し直しを取り消す" if pending else "対局中断")
        self.interrupt_match_action.setEnabled(controller is not None and controller.can_interrupt_match())
        self.resign_action.setEnabled(controller is not None and controller.human_turn_to_resign() is not None)

    def _set_turn(self, text: str) -> None:
        self.turn_label.setText(text)

    def _set_phase(self, text: str) -> None:
        self.phase_label.setText(text)

    # =========================
    # 持ち駒表示
    # =========================

    def _update_hand_selection(
        self,
        side: str | None,
        piece: str | None,
    ) -> None:
        self.black_hand_stand.set_selected_piece(piece if side == "black" else None)
        self.white_hand_stand.set_selected_piece(piece if side == "white" else None)

    # =========================
    # 成りUI
    # =========================

    def _show_promotion_buttons(self, square: str) -> None:
        self._promotion_square = square
        self._reposition_promotion_widget()

    def _hide_promotion_buttons(self) -> None:
        self._promotion_square = None
        self.promotion_widget.hide()

    def _reposition_promotion_widget(self) -> None:
        if self._promotion_square is None:
            return

        rect = self.board_widget.get_square_rect_f(self._promotion_square)
        board = self.board_widget
        minimum = self.promotion_widget.minimumSizeHint()
        if rect is None or board.width() < minimum.width() or board.height() < minimum.height():
            self.promotion_widget.hide()
            return

        width = min(board.width(), max(minimum.width(), round(rect.width()) - 4))
        height = min(board.height(), max(minimum.height(), round(rect.height()) - 4))
        self.promotion_widget.setFixedSize(width, height)
        x = max(0, min(round(rect.center().x() - width / 2), board.width() - width))
        y = max(0, min(round(rect.center().y() - height / 2), board.height() - height))

        font = QFont()
        font.setBold(True)
        font.setPixelSize(max(13, round(rect.height() * 0.22)))
        self.promote_button.setFont(font)
        self.no_promote_button.setFont(font)
        self.promotion_widget.move(x, y)
        self.promotion_widget.raise_()
        self.promotion_widget.show()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.clock_timer.stop()
        if self.controller.drain_ai_turns():
            event.ignore()
            if self.isEnabled():
                self.setEnabled(False)
                self._set_status("AI エンジンの終了を待っています。")
            if not self._close_retry.isActive():
                self._close_retry.start(50)
            return
        self._close_retry.stop()
        self.debug_window.close()
        super().closeEvent(event)

    # =========================
    # 対局ウィンドウUI
    # =========================

    def _on_resign_clicked(self) -> None:
        turn = self.controller.human_turn_to_resign()
        if turn is None:
            return
        side = "先手" if turn.side == "black" else "後手"
        confirm = QMessageBox.question(
            self, "投了の確認", f"{side}が投了しますか？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if confirm == QMessageBox.StandardButton.Yes:
            self.controller.resign(turn)

    def _confirm_rematch(self, status, method) -> bool:
        return QMessageBox.question(
            self, "指し直しの確認", f"{status}\n{method.value}を開始しますか？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Yes

    def _on_match_clicked(self) -> None:
        if self.match_setting_dialog.exec():
            settings = self.match_setting_dialog.get_settings()
            self.controller.new_game_from_settings(settings)

    # =========================
    # 表示UI
    # =========================

    def _show_debug_window(self) -> None:
        self.debug_window.show()
        self.debug_window.raise_()
        self.debug_window.activateWindow()

    def _on_flip_board_toggled(self, checked: bool) -> None:
        self.board_display_group.set_flipped(checked)

if __name__ == "__main__":
    from PySide6.QtWidgets import QApplication

    app = QApplication([])

    window = MainWindow()
    window.show()

    app.exec()
