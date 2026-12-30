from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path

from PySide6.QtCore import QEvent, QSettings, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QFont, QKeySequence, QResizeEvent
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


from source.controller.analysis_controller import AnalysisController, AnalysisEngine, AnalysisState
from source.controller.analysis_study import AnalysisStudy
from source.controller.game_controller import GameController
from source.controller.game_result import GameResult
from source.controller.match_controller import GameState
from source.controller.record_analysis_controller import RecordAnalysisController, RecordAnalysisState
from source.core.position import Position
from source.engine.search_info import SearchSnapshot
from source.engine.search_limits import AnalysisSearchSettings
from source.gui.ai_move_preferences import load_ai_move_min_ms, store_ai_move_min_ms
from source.gui.analysis_board_input import AnalysisBoardInput
from source.gui.analysis_navigation import AnalysisNavigation
from source.gui.analysis_panel import AnalysisPanel
from source.gui.analysis_settings_dialog import AnalysisSettingsDialog, load_analysis_settings, store_analysis_settings
from source.gui.autosave_preferences import load_autosave_preferences, store_autosave_preferences
from source.gui.autosave_status import AutosaveDetailsDialog
from source.gui.board_display_group import BoardDisplayGroup
from source.gui.move_list_widget import MoveListWidget
from source.gui.match_setting_dialog import MatchSettingDialog
from source.gui.debug_window import DebugWindow
from source.gui.game_result_dialog import GameResultDialog
from source.gui.game_result_preferences import load_show_game_result, store_show_game_result
from source.gui.kifu_io import KifuFileActions
from source.gui.kifu_save_manager import AUTOSAVE_LIMIT, AutoSaveState
from source.gui.record_analysis_io import RecordAnalysisIO
from source.gui.record_analysis_panel import RecordAnalysisPanel
from source.gui.record_analysis_settings import RecordAnalysisSettingsDialog
from source.gui.replay_panel import ReplayPanel
from source.gui.replay_preparation import ReplayPreparation
from source.gui.evaluation_graph import EvaluationGraphData, GraphData, WinRateGraphData
from source.gui.search_info_panel import SearchInfoPanel
from source.gui.seat_info import accent
from source.core.move import Move
from source.kifu.ki2_diagnostics import Ki2ReadCancelled, Ki2SaveError
from source.kifu.file_identity import inspect_target
from source.kifu.ki2_reader import Ki2LoadResult
from source.kifu.autosave import AutosaveSettings
from source.kifu.live_record import CapturedGameRecord, CapturedPlacementRecord
from source.kifu.model import PlayerKind
from source.kifu.placement_file import PlacementLoadResult
from source.kifu.record_analysis import RecordAnalysis
from source.kifu.record_analysis_file import RecordAnalysisArchive
from source.kifu.replay import PreparedReplay, ReplayCancelled, ReplaySession, ReplaySource


_AnalysisOptions = tuple[AnalysisEngine, AnalysisSearchSettings]


@dataclass(frozen=True, slots=True)
class _ReplayRequest:
    number: int
    identity: tuple[int, int, int, int]
    current_match: bool
    view_generation: int
    path: Path | None
    analysis: _AnalysisOptions | None = None


class _ResultDisplay(Enum):
    NEW = auto()
    PENDING = auto()
    AUTO_SHOWN = auto()
    MANUAL_SHOWN = auto()
    DISMISSED = auto()
    SKIPPED = auto()


_AUTOSAVE_TEXT = {
    AutoSaveState.WAITING: "保存待機中",
    AutoSaveState.SAVING: "保存中",
    AutoSaveState.SAVED: "保存済み",
    AutoSaveState.FAILED: "保存失敗",
    AutoSaveState.UNACCEPTED: "未受付",
    AutoSaveState.CANCELLED: "取消",
}


class MainWindow(QMainWindow):
    """アプリ全体のメインウィンドウを管理する。"""

    LIVE_MOVE_LIST_MIN_HEIGHT = 100
    NOTICE_MOVE_LIST_MIN_HEIGHT = 60

    def __init__(self, *, kifu_settings: QSettings | None = None) -> None:
        super().__init__()
        self.setWindowTitle("66将棋GUI")
        self.resize(1100, 620)

        self.board_display_group = BoardDisplayGroup()
        self.board_widget = self.board_display_group.board_widget
        self.white_hand_stand = self.board_display_group.white_hand_stand
        self.black_hand_stand = self.board_display_group.black_hand_stand

        self.status_label = QLabel("状態: 対局を開始してください。")
        self.turn_label = QLabel("手番: 未設定")
        self.phase_label = QLabel("フェーズ: 未設定")

        self.status_label.setWordWrap(True)
        self.status_label.setFixedHeight(54)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.clock_label = QLabel("先手: --:-- / 後手: --:--")

        self.move_list_widget = MoveListWidget(follow_selection_on_resize=True)
        self.move_list_widget.setMinimumHeight(self.LIVE_MOVE_LIST_MIN_HEIGHT)

        self.match_setting_dialog = MatchSettingDialog(self)

        self._promotion_square: str | None = None
        self._replay: ReplaySession | None = None
        self._live_last_move: Move | None = None
        self._replay_request: _ReplayRequest | None = None
        self._request_number = 0
        self._view_generation = 0
        self._match_dialog_active = False
        self._rematch_dialog_active = False
        self._closing_window = False
        self._search_view_identity: tuple[int, int] | None = None
        self._search_visible = False
        self._panel_heights: dict[QWidget, int] = {}
        self._compact = False
        self._compact_page = "board"
        self._layout_key = None
        self._record_panel_active = False
        self._record_analysis_panel: RecordAnalysisPanel | None = None
        self._record_options: _AnalysisOptions | None = None
        self._record_study: tuple[ReplaySession, int, _AnalysisOptions] | None = None
        self._record_saved: tuple[RecordAnalysis, int, Path] | None = None
        self._record_load: tuple[Path, RecordAnalysisArchive] | None = None
        self._analysis: AnalysisStudy | None = None
        self._analysis_options: _AnalysisOptions | None = None
        self._analysis_leaving = False
        self._analysis_dialog_active = False
        self._analysis_variation = False
        self._analysis_live_last_move: Move | None = None
        self._search_graph_key: tuple | None = None
        self._search_graph_data: GraphData | None = None
        self._game_result_dialog: GameResultDialog | None = None
        self._game_result_key: tuple[int, int] | None = None
        self._queued_game_result_key: tuple[int, int] | None = None
        self._restore_game_result_key: tuple[int, int] | None = None
        self._result_display = _ResultDisplay.NEW
        self._close_discard = False
        self.exit_save_review = False
        self._deferred_replay: tuple[int, PreparedReplay | None, Exception | None] | None = None
        self._notice_action: Callable[[], object] | None = None
        self._notice_detail: Callable[[], object] | None = None
        self._replay_preparation = ReplayPreparation(self)
        self._replay_preparation.completed.connect(self._on_replay_prepared)
        self.file_actions = KifuFileActions(self, kifu_settings)

        self._setup_menu()
        self._setup_ui()
        self.autosave_status = QLabel()
        self.autosave_status.setTextFormat(Qt.TextFormat.PlainText)
        self.autosave_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.statusBar().addWidget(self.autosave_status, 1)
        autosave_detail = QPushButton("自動保存の詳細…")
        autosave_detail.clicked.connect(self._show_autosave_details)
        self.statusBar().addPermanentWidget(autosave_detail)
        self.statusBar().messageChanged.connect(self._update_header)
        self.setMinimumHeight(self.play_area.minimumHeight() + self.menuBar().sizeHint().height()
                              + self.command_bar.sizeHint().height() + self.search_splitter.frameWidth() * 2 + 1)
        self._autosave_details: AutosaveDetailsDialog | None = None
        self._setup_promotion_widget()
        self.board_display_group.geometry_changed.connect(self._reposition_promotion_widget)

        self.debug_window = DebugWindow(settings=self.file_actions.dialogs.settings)

        self._search_timer = QTimer(self)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._refresh_search_panel)
        self.search_panel.refresh_requested.connect(self._refresh_search_panel)
        self.clock_timer = QTimer(self)
        self.clock_timer.timeout.connect(self._update_clock_label)
        self.clock_timer.start(200)
        self._close_retry = QTimer(self)
        self._close_retry.setSingleShot(True)
        self._close_retry.timeout.connect(self.close)
        self._match_action_refresh = QTimer(self)
        self._match_action_refresh.setSingleShot(True)
        self._match_action_refresh.timeout.connect(self._update_match_actions)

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
            debug_log=self.debug_window.inbox,
            confirm_rematch=self._confirm_rematch,
            turn_side_callback=self.board_display_group.set_turn_side,
            on_autosave=self.file_actions.saves.submit_auto,
            autosave_backlogged=self.file_actions.saves.backlogged,
            on_game_result=self._on_game_result,
        )
        self.analysis_controller = AnalysisController(self, can_open=self._can_open_analysis)
        self.record_analysis_controller = RecordAnalysisController(self)
        self._record_io = RecordAnalysisIO(self)
        self._record_io.completed.connect(self._record_file_finished)
        self._analysis_input = AnalysisBoardInput(
            self._analysis_input_position, self._apply_analysis_move, self._draw_analysis_selection,
            self._show_analysis_promotion, lambda message: self.statusBar().showMessage(message, 2500),
        )

        self._connect_signals()
        self._replay_preparation.busy_changed.connect(self._update_match_actions)
        self.file_actions.saves.changed.connect(self._autosave_changed)
        self.interrupt_match_action.triggered.connect(self.controller.interrupt_match)
        self._update_match_actions()
        self._layout_window()

    def _setup_menu(self) -> None:
        menu_bar = self.menuBar()

        self.file_menu = menu_bar.addMenu("ファイル(&F)")
        self.open_kifu_action = self.file_menu.addAction("棋譜を開く…")
        self.open_kifu_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Open))
        self.open_kifu_action.triggered.connect(self.file_actions.open)
        self.save_kifu_action = self.file_menu.addAction("棋譜を保存…")
        self.save_kifu_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Save))
        self.save_kifu_action.triggered.connect(self.file_actions.save)
        self.file_menu.aboutToShow.connect(self._update_match_actions)

        self.pause_match_action = menu_bar.addAction("一時停止")
        self.pause_match_action.setEnabled(False)
        self.pause_match_action.triggered.connect(self._on_pause_match_clicked)

        self.match_operations_menu = menu_bar.addMenu("対局操作")
        self.match_operations_menu.aboutToShow.connect(self._update_match_actions)
        self.match_action = self.match_operations_menu.addAction("新規対局…")
        self.match_action.setShortcut(QKeySequence("Alt+G"))
        self.match_action.triggered.connect(self._on_match_clicked)
        self.undo_action = self.match_operations_menu.addAction("1手戻す")
        self.undo_action.triggered.connect(self._on_undo_clicked)
        self.interrupt_match_action = self.match_operations_menu.addAction("対局を中断して終了")
        self.interrupt_match_action.setEnabled(False)
        self.resign_action = menu_bar.addAction("投了…")
        self.resign_action.setEnabled(False)
        self.resign_action.triggered.connect(self._on_resign_clicked)
        self.analysis_action = self.match_operations_menu.addAction("AI検討…")
        self.analysis_action.triggered.connect(self.request_analysis)
        self.record_analysis_action = self.match_operations_menu.addAction("棋譜解析")
        self.record_analysis_action.triggered.connect(self.show_record_analysis)

        view_menu = menu_bar.addMenu("表示(&V)")

        self.debug_action = view_menu.addAction("デバッグウィンドウ(&D)")
        self.debug_action.triggered.connect(self._show_debug_window)
        self.search_info_action = view_menu.addAction("AIの探索情報")
        self.search_info_action.setCheckable(True)
        self.search_info_action.toggled.connect(self._toggle_search_panel)

        self.flip_board_action = view_menu.addAction("盤面反転(&F)")
        self.flip_board_action.setCheckable(True)
        self.flip_board_action.toggled.connect(self._on_flip_board_toggled)
        self.replay_match_action = view_menu.addAction("この対局の棋譜を閲覧")
        self.replay_match_action.setEnabled(False)
        self.replay_match_action.triggered.connect(self.request_current_replay)
        self.game_result_action = view_menu.addAction("この対局の結果…")
        self.game_result_action.setEnabled(False)
        self.game_result_action.triggered.connect(self._show_game_result_from_menu)
        view_menu.addAction("自動保存の詳細…", self._show_autosave_details)

    def _command(self, action: QAction, label: str = "") -> QToolButton:
        button = QToolButton()
        button.setDefaultAction(action)
        if label:
            button.setText(label)
            action.changed.connect(lambda: button.setText(label))
        button.setFocusPolicy(Qt.StrongFocus)
        button.setMinimumHeight(32)
        button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        return button

    def _setup_ui(self) -> None:
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.command_bar = QWidget()
        commands = QHBoxLayout(self.command_bar)
        commands.setContentsMargins(8, 5, 8, 5)
        commands.setSpacing(6)
        self.match_button = self._command(self.match_action, "新規対局…")
        self.pause_button = self._command(self.pause_match_action)
        self.undo_button = self._command(self.undo_action)
        self.flip_button = self._command(self.flip_board_action, "盤面反転")
        self.page_button = QPushButton("棋譜")
        self.panel_button = QPushButton("探索情報")
        self.page_button.clicked.connect(self._toggle_kifu_page)
        self.panel_button.clicked.connect(self._toggle_panel_page)
        for button in (self.match_button, self.pause_button, self.undo_button, self.flip_button,
                       self.page_button, self.panel_button):
            button.setMinimumHeight(32)
            commands.addWidget(button)
        self.mode_label = QLabel()
        self.mode_label.setTextFormat(Qt.PlainText)
        self.mode_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        font = self.mode_label.font()
        font.setPixelSize(16)
        font.setBold(True)
        self.mode_label.setFont(font)
        commands.addWidget(self.mode_label, 1)
        layout.addWidget(self.command_bar)
        self.search_splitter = QSplitter(Qt.Orientation.Vertical)
        self.search_splitter.setChildrenCollapsible(False)
        self.search_splitter.setHandleWidth(8)
        layout.addWidget(self.search_splitter, 1)
        self.play_area = QWidget()
        self.search_splitter.addWidget(self.play_area)
        self.play_area.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.play_area.setMinimumHeight(self.board_display_group.minimumSizeHint().height() + 8)

        root_layout = QHBoxLayout(self.play_area)
        root_layout.setContentsMargins(8, 4, 8, 4)
        root_layout.setSpacing(10)

        right_panel = QWidget()
        self.sidebar = QScrollArea()
        self.sidebar.setFrameShape(QFrame.NoFrame)
        self.sidebar.setWidgetResizable(True)
        self.sidebar.setWidget(right_panel)
        self.sidebar.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Ignored)

        self.right_layout = QVBoxLayout()
        self.right_layout.setContentsMargins(0, 0, 0, 0)
        self.right_layout.setSpacing(6)
        live_page = QWidget()
        live_page.setLayout(self.right_layout)

        self.right_layout.addWidget(self.status_label)
        self.right_layout.addWidget(self.turn_label)
        self.right_layout.addWidget(self.phase_label)
        self.right_layout.addWidget(self.clock_label)
        self.kifu_heading = QLabel("棋譜")
        font = self.kifu_heading.font()
        font.setBold(True)
        font.setPixelSize(16)
        self.kifu_heading.setFont(font)
        self.right_layout.addWidget(self.kifu_heading)
        self.move_list_widget.setSpacing(3)
        self.move_list_widget.setFont(QFont(self.font().family(), 10))
        self.move_list_widget.setUniformItemSizes(True)
        self.right_layout.addWidget(self.move_list_widget, stretch=1)

        panel_layout = QVBoxLayout(right_panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(6)
        self.replay_notice = QWidget()
        notice_layout = QVBoxLayout(self.replay_notice)
        notice_layout.setContentsMargins(0, 0, 0, 0)
        notice_layout.setSpacing(4)
        self.replay_notice_label = QLabel()
        self.replay_notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self.replay_notice_label.setWordWrap(True)
        self.replay_notice_button = QPushButton()
        self.replay_notice_detail_button = QPushButton("詳細…")
        self.replay_notice_progress = QProgressBar()
        self.replay_notice_progress.setRange(0, 0)
        self.replay_notice_progress.setTextVisible(False)
        self.replay_notice_progress.setFixedHeight(5)
        notice_layout.addWidget(self.replay_notice_label)
        notice_layout.addWidget(self.replay_notice_progress)
        notice_buttons = QHBoxLayout()
        notice_buttons.addWidget(self.replay_notice_detail_button)
        notice_buttons.addWidget(self.replay_notice_button)
        notice_layout.addLayout(notice_buttons)
        self.replay_notice.hide()
        panel_layout.addWidget(self.replay_notice)

        self.replay_panel = ReplayPanel()
        self.analysis_navigation = AnalysisNavigation()
        self._right_pages = QStackedWidget()
        self._right_pages.addWidget(live_page)
        self._right_pages.addWidget(self.replay_panel)
        self._right_pages.addWidget(self.analysis_navigation)
        panel_layout.addWidget(self._right_pages, 1)

        root_layout.addWidget(self.board_display_group, stretch=1)
        root_layout.addWidget(self.sidebar)

        self.search_panel = SearchInfoPanel()
        self.analysis_panel = AnalysisPanel()
        self.analysis_panel.setParent(self)
        self.search_splitter.addWidget(self.search_panel)
        self.search_splitter.setStretchFactor(0, 1)
        self.search_splitter.setStretchFactor(1, 0)
        self.search_panel.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.search_splitter.splitterMoved.connect(self._remember_split)
        self.setCentralWidget(central)
        self.setMinimumWidth(self.board_display_group.minimumSizeHint().width() + 16)
        self._style_commands()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.PaletteChange and hasattr(self, "pause_button"):
            self._style_commands()

    def _style_commands(self) -> None:
        palette = self.palette()
        text = "#102929" if palette.window().color().lightness() < 128 else "white"
        self.pause_button.setStyleSheet(
            f"QToolButton:enabled {{ background: {accent(palette).name()}; color: {text}; "
            "border-radius: 4px; padding: 5px; font-weight: bold; }"
            "QToolButton:enabled:focus { border: 2px solid palette(window-text); }"
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if hasattr(self, "controller"):
            self._layout_window()

    def _remember_split(self) -> None:
        if not self._compact:
            height = self.search_splitter.sizes()[1]
            if height:
                self._panel_heights[self.search_splitter.widget(1)] = height

    def _toggle_kifu_page(self) -> None:
        self._compact_page = "board" if self._compact_page == "kifu" else "kifu"
        self._layout_window()
        if self._compact_page == "kifu":
            self._right_pages.currentWidget().findChild(MoveListWidget).setFocus()
        else:
            self.board_widget.setFocus()

    def _toggle_panel_page(self) -> None:
        if self._compact and self._compact_page == "panel":
            self._compact_page = "board"
        elif self.search_info_action.isChecked() or self._analysis is not None or self._record_panel_active:
            self._compact_page = "panel"
        else:
            self.search_info_action.trigger()
            return
        self._layout_window()
        if self._compact_page == "panel":
            self.search_splitter.widget(1).focusNextChild()
        else:
            self.board_widget.setFocus()

    def _layout_window(self) -> None:
        """Keep the actual panel instances, including their selections, across page changes."""
        splitter = self.search_splitter
        panel = splitter.widget(1)
        active = panel is not self.search_panel or self.search_info_action.isChecked()
        available = self.height() - self.menuBar().sizeHint().height()
        board_height = self.board_display_group.minimumSizeHint().height()
        button_height = max(max(button.minimumHeight(), button.sizeHint().height()) for button in (
            self.match_button, self.pause_button, self.undo_button, self.flip_button))
        required = board_height + button_height
        if active:
            required += splitter.handleWidth() + panel.minimumSizeHint().height()
        compact = self.width() < 800 or available < required + 2
        if compact != self._compact:
            self._compact = compact
            notice_requires_action = not self.replay_notice.isHidden() and (
                not self.replay_notice_progress.isHidden() or not self.replay_notice_detail_button.isHidden()
                or self.replay_notice_button.text() != "閉じる"
            )
            self._compact_page = "kifu" if compact and notice_requires_action else "board"
        if not active and self._compact_page == "panel":
            self._compact_page = "board"
        show_status = not compact and available >= required + 18 + self.statusBar().sizeHint().height()
        tight = not compact and available < required + 18
        key = (self.width(), self.height(), panel, active, compact, self._compact_page, show_status, tight,
               self.search_info_action.isEnabled())
        if key == self._layout_key:
            return
        self._layout_key = key
        # Prefer reducing margins to shrinking the squares or clipping the panel.
        self.command_bar.layout().setContentsMargins(8, 1 if tight else 5, 8, 1 if tight else 5)
        margin = 0 if tight else 4
        self.play_area.layout().setContentsMargins(8, margin, 8, margin)
        self.play_area.setMinimumHeight(board_height + margin * 2)
        panel_page = compact and self._compact_page == "panel"
        kifu_page = compact and self._compact_page == "kifu"
        self.play_area.setVisible(not panel_page)
        self.board_display_group.setVisible(not kifu_page)
        self.sidebar.setVisible(not compact or kifu_page)
        if not compact:
            self.sidebar.setFixedWidth(max(210, min(296, self.width() - 584, self.width() // 4)))
        else:
            self.sidebar.setMinimumWidth(0)
            self.sidebar.setMaximumWidth(16777215)
        for label in (self.turn_label, self.phase_label, self.clock_label):
            label.setVisible(kifu_page)
        self.statusBar().setVisible(show_status)
        for button in (self.match_button, self.pause_button, self.undo_button, self.flip_button):
            button.setMinimumWidth(0 if compact else 100)
        self.page_button.setVisible(compact)
        self.page_button.setText("盤面" if kifu_page else "棋譜")
        self.panel_button.setVisible(compact and (active or self.search_info_action.isEnabled()))
        self.panel_button.setText("盤面" if panel_page else "AI検討" if panel is self.analysis_panel
                                  else "棋譜解析" if panel is self._record_analysis_panel else "探索情報")
        if self.search_panel.page_hidden and not active:
            self.search_panel.stop_display()
        self.search_panel.page_hidden = panel is self.search_panel and active and compact and not panel_page
        show_panel = active and (not compact or panel_page)
        was_hidden = panel.isHidden()
        panel.setVisible(show_panel)
        if show_panel and not compact:
            # Keep the requested height even when an intermediate size temporarily clamps it.
            usable = splitter.contentsRect().height() - splitter.handleWidth()
            ratio = 0.28 if panel is self.search_panel else 0.32
            height = self._panel_heights.setdefault(panel, round(usable * ratio))
            splitter.setSizes([max(1, usable - height), height])
        if show_panel and was_hidden and panel is self._record_analysis_panel:
            panel.select_ply(self._replay.ply)
        if show_panel and was_hidden and panel is self.search_panel:
            self._refresh_search_panel()
        self._update_header()

    def _update_header(self) -> None:
        if not hasattr(self, "controller"):
            return
        match = self.controller.match_controller
        position = match.position
        seats = self.board_display_group.seats
        turn = "black" if self.black_hand_stand.active else "white"
        record = self._replay.prepared.record if self._replay is not None else None
        if self._analysis is not None:
            record = self._analysis.session.record
            mode = "AI検討"
            if self._analysis.preview is not None:
                mode += "・PV再生"
            elif self._analysis_variation:
                mode += "・仮手順"
            progress = " ".join(self.analysis_navigation.position_label.text().split())
        elif self._replay is not None:
            mode = "棋譜解析" if self._record_panel_active else "棋譜閲覧"
            progress = f"{self._replay.phase} {self._replay.phase_ply}手"
            if self._replay.phase == "対局" and self._replay.ply == self._replay.prepared.placement_plies:
                progress = "配置完了・対局0手"
        else:
            mode = {
                GameState.PREPARING: "準備中", GameState.PAUSED: "一時停止",
                GameState.PAUSING: "停止処理中", GameState.ENDED: "終局",
                GameState.WAIT_AI: "AI思考中", GameState.WAIT_AI_MOVE: "AI着手待ち",
            }.get(match.state, "配置中" if position.phase == "配置" else "対局中")
            plies = len(position.move_history)
            boundary = match.battle_start.history_boundary if match.battle_start is not None else 0
            progress = f"配置 {plies}/12手" if position.phase == "配置" else f"対局 {plies - boundary}手"
            self.kifu_heading.setText(f"棋譜　　通算 {plies} 手")
            if match.is_unstarted:
                mode, progress = "対局開始前", "配置"
        active = not match.is_ended() or record is not None or self._analysis is not None
        turn_text = f"　{seats[turn].title}の手番" if self._analysis is None and active else ""
        normal = mode in ("配置中", "対局中")
        detail = progress.partition(" ")[2] if normal else progress
        title = f"{mode}　{detail}{turn_text}"
        message = self.statusBar().currentMessage() if self.statusBar().isHidden() else ""
        self.mode_label.setToolTip("\n".join(filter(None, (title, message, self.status_label.text()))))
        self.mode_label.setAccessibleName(message or title)
        if self._compact:
            title = f"{progress} {seats[turn].title}" if normal else mode
        if message:
            title = message
        self.mode_label.setText(self.mode_label.fontMetrics().elidedText(title, Qt.ElideRight,
                                                                         self.mode_label.width()))
        _, black, white = self.controller.save_name_parts()
        for side, name, player in (("black", black, match.black_player), ("white", white, match.white_player)):
            kind, engine = "", ""
            clock, rule = "—", ""
            if record is not None:
                saved = getattr(record, side)
                name = saved.name
                kind = {PlayerKind.HUMAN: "人間", PlayerKind.AI: "AI"}.get(saved.kind, "")
                engine = saved.engine.name if saved.engine else ""
                clock = "閲覧" if self._analysis is None else "検討"
            elif self._analysis is not None:
                name, clock = "", "検討"
            elif not match.is_unstarted and player is not None:
                kind = "人間" if player.is_human else "AI"
                if not player.is_human:
                    identity = player.identity_for_match(match.match_id)
                    engine = (identity.name if identity else None) or Path(player.engine_path).name
                timer = self.controller.match_clock
                if timer is not None:
                    clock = timer.side_display_text(side)
                    if timer.time_mode == "byoyomi":
                        rule = f"秒読み {timer.byoyomi_ms[side] / 1000:g}秒"
                    elif timer.time_mode == "increment":
                        rule = f"加算 +{timer.increment_ms[side] / 1000:g}秒"
                    elif timer.time_mode == "main_time":
                        rule = "持ち時間"
            seats[side].set_info(str(name or engine or ""), kind, clock, rule, active and side == turn, engine or "")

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
        self.replay_panel.seek_requested.connect(self.seek_replay)
        self.replay_panel.return_requested.connect(self.leave_replay)
        self.replay_panel.analysis_button.clicked.connect(self.show_record_analysis)
        self.replay_notice_button.clicked.connect(self._on_notice_action)
        self.replay_notice_detail_button.clicked.connect(self._on_notice_detail)

        self.promote_button.clicked.connect(lambda: self._choose_promotion(True))
        self.no_promote_button.clicked.connect(lambda: self._choose_promotion(False))

        self.black_hand_stand.hand_piece_clicked.connect(self.controller.select_hand_piece)
        self.white_hand_stand.hand_piece_clicked.connect(self.controller.select_hand_piece)

        self.black_hand_stand.hand_cancel_requested.connect(self.controller.cancel_hand_selection)
        self.white_hand_stand.hand_cancel_requested.connect(self.controller.cancel_hand_selection)
        self.board_widget.square_clicked.connect(self._analysis_input.click_square)
        self.board_widget.cancel_requested.connect(self._cancel_selection)
        self.setTabOrder(self.flip_button, self.page_button)
        self.setTabOrder(self.panel_button, self.board_widget)
        self.setTabOrder(self.board_widget, self.black_hand_stand)
        self.setTabOrder(self.black_hand_stand, self.white_hand_stand)
        self.setTabOrder(self.white_hand_stand, self.move_list_widget)
        for stand in (self.black_hand_stand, self.white_hand_stand):
            stand.hand_piece_clicked.connect(self._analysis_input.select_hand)
            stand.hand_cancel_requested.connect(self._analysis_input.cancel_hand)
        self.analysis_navigation.seek_requested.connect(self._seek_analysis)
        self.analysis_navigation.step_requested.connect(self._step_analysis)
        self.analysis_navigation.endpoint_requested.connect(self._analysis_endpoint)
        self.analysis_navigation.return_requested.connect(self._return_analysis_record)
        self.analysis_navigation.adopt_requested.connect(self._adopt_analysis_pv)
        self.analysis_panel.start_requested.connect(self._start_analysis)
        self.analysis_panel.stop_requested.connect(self._stop_analysis)
        self.analysis_panel.settings_requested.connect(self._configure_analysis)
        self.analysis_panel.close_requested.connect(self.leave_analysis)
        self.analysis_panel.pv_requested.connect(self._preview_analysis_pv)
        self.analysis_controller.state_changed.connect(self._analysis_state_changed)
        self.record_analysis_controller.changed.connect(self._record_analysis_changed)

    def _cancel_selection(self) -> None:
        if self._analysis is not None:
            self._analysis_input.clear()
        elif self._replay is None and self.controller.match_controller.state is GameState.WAIT_HUMAN:
            self.controller.clear_human_selection()
            self._set_status("選択を解除しました。")

    def _update_clock_label(self) -> None:
        if self._replay is not None or self._analysis is not None or self._closing_window:
            return
        self.controller.check_timeout()
        self.clock_label.setText(self.controller.get_clock_display_text())
        self._update_match_actions()
        request = self._replay_request
        if request is not None and request.identity != self.controller.replay_identity:
            self._cancel_replay_request()
            self._show_replay_notice("対局状態が変わったため、棋譜の準備を取り消しました。")

    def _on_undo_clicked(self) -> None:
        if (self._analysis is not None or self._match_dialog_active or self._rematch_dialog_active
                or QApplication.activeModalWidget() is not None):
            return
        if self.controller.game_result is not None and self.controller.terminal_undo_unavailable() is None:
            self._suspend_game_result()
        self.controller.undo_move()
        self._update_match_actions()

    def _on_pause_match_clicked(self) -> None:
        if not self.pause_match_action.isEnabled() or self._pause_action_blocked():
            return
        if self.controller.match_controller.state is GameState.PAUSED:
            self.controller.resume_match()
        elif self.controller.match_controller.state is not GameState.PAUSING:
            self.controller.pause_match()
        self._update_clock_label()

    def _pause_action_blocked(self) -> bool:
        return (self._analysis is not None or self._closing_window or self._match_dialog_active or self._rematch_dialog_active
                or self.file_actions.dialog is not None or QApplication.activeModalWidget() is not None)

    def _set_status(self, text: str) -> None:
        full_text = f"状態: {text}"
        self.status_label.setText(full_text)
        self.status_label.setToolTip(full_text)
        self.page_button.setToolTip(full_text)
        if hasattr(self, "controller"):
            self._update_match_actions()
            if not self._closing_window:
                # The status can be sent while the match is still committing its update.
                self._match_action_refresh.start(0)

    def _update_match_actions(self) -> None:
        controller = self.controller
        pending = controller.rematch_pending
        match = controller.match_controller
        if match.state is GameState.PAUSING:
            label, enabled = "停止処理中…", False
        elif match.state is GameState.PAUSED:
            label, enabled = "対局再開", controller.can_resume_match()
        else:
            label, enabled = "一時停止", controller.can_pause_match()
        self.pause_match_action.setText(label)
        self.pause_match_action.setEnabled(enabled and not self._pause_action_blocked())
        self.interrupt_match_action.setText("指し直しを取り消す" if pending else "対局を中断して終了")
        idle_view = self._analysis is None and not self._analysis_dialog_active
        self.interrupt_match_action.setEnabled(idle_view and controller.can_interrupt_match())
        self.resign_action.setEnabled(idle_view and controller.human_turn_to_resign() is not None)
        self.analysis_action.setEnabled(self._can_open_analysis(allow_record_stop=True))
        record_available = self._can_show_record_analysis()
        self.record_analysis_action.setEnabled(record_available)
        self.replay_panel.analysis_button.setEnabled(record_available)
        self.analysis_action.setStatusTip("未対局、対局終了後、棋譜閲覧中の局面を検討します。")
        self.replay_match_action.setEnabled(
            not self._closing_window and not self._match_dialog_active and controller.is_ended()
            and self._replay_request is None and self._current_replay_unavailable() is None
        )
        self.open_kifu_action.setEnabled(self.file_actions.open_unavailable() is None)
        self.save_kifu_action.setEnabled(self.file_actions.save_unavailable() is None)
        self.match_action.setEnabled(idle_view and not self._closing_window and not self.record_analysis_controller.busy
                                     and not self._record_io.busy)
        self.undo_action.setEnabled(idle_view and not self._closing_window and controller.can_undo()
                                    and not self._match_dialog_active and not self._rematch_dialog_active)
        self.undo_action.setText("2手戻す" if controller.undo_plies == 2 else "1手戻す")
        self._sync_search_panel()
        self._refresh_autosave_status()
        self._refresh_game_result_action()
        self._update_header()

    def _search_ai_players(self) -> dict:
        match = self.controller.match_controller
        return {side: player for side, player in (("black", match.black_player), ("white", match.white_player))
                if player is not None and not player.is_human}

    def _toggle_search_panel(self, checked: bool) -> None:
        self._search_visible = checked
        self._sync_search_panel()
        if self._compact and checked:
            self._compact_page = "panel"
            self._layout_window()
        self._refresh_search_panel()

    def _sync_search_panel(self) -> None:
        identity = self.controller.search_view_identity
        players = self._search_ai_players()
        if identity != self._search_view_identity:
            self._search_view_identity = identity
            self._search_visible = len(players) == 2
            self._search_graph_key = None
            self._search_graph_data = None
            self.search_panel.reset_match()
        analyzing = self._analysis is not None and not self._closing_window
        available = bool(players) and self._replay is None and not analyzing and not self._closing_window
        visible = available and self._search_visible
        with QSignalBlocker(self.search_info_action):
            self.search_info_action.setEnabled(available)
            self.search_info_action.setChecked(visible)
        if self.search_splitter.widget(1) is self.search_panel:
            if not visible and not self.search_panel.isHidden():
                self._remember_split()
            self._layout_window()
        if (visible or analyzing) and not self._search_timer.isActive():
            self._search_timer.start()
        elif not visible and not analyzing:
            self._search_timer.stop()
        if not visible:
            self._release_search_graph()
        elif self.controller.is_ended():
            # A short match can end before the first periodic panel refresh.
            self.search_panel.set_experimental_status(*self.controller.experimental_wdl_status())

    def _release_search_graph(self) -> None:
        if self._search_graph_key is not None:
            self._search_graph_key = None
            self._search_graph_data = None
            self.search_panel.clear_graph()

    def _refresh_search_panel(self) -> None:
        if not hasattr(self, "controller"):
            return
        if self._analysis is not None and not self._closing_window:
            self._refresh_analysis_panel()
            return
        if self.search_panel.page_hidden and not self.search_panel.expanded_visible:
            return
        if self._closing_window or not (self.search_panel.isVisible() or self.search_panel.page_hidden):
            self._release_search_graph()
            return
        match = self.controller.match_controller
        players = self._search_ai_players()
        engines = {}
        for side, player in players.items():
            identity = player.identity_for_match(match.match_id)
            engines[side] = (identity.name if identity else None) or Path(player.engine_path).name
        idle = {GameState.PREPARING: "エンジン準備中", GameState.ENDED: "終局"}.get(match.state, "手番待ち")
        self.search_panel.refresh(self.controller.search_info_snapshot(), engines, idle)
        self.search_panel.set_experimental_status(*self.controller.experimental_wdl_status())
        if self.search_panel.wants_graph:
            boundary = match.battle_start.history_boundary if match.battle_start is not None else None
            plies = len(match.position.move_history)
            perspective = self.search_panel.win_rate_perspective
            key = (match.match_id, match.undo_generation, plies, boundary, tuple(engines), perspective is not None)
            if key != self._search_graph_key:
                self._search_graph_key = key
                if perspective is not None:
                    self._search_graph_data = WinRateGraphData(self.controller.win_rate_history(),
                                                              plies, boundary, tuple(engines), perspective)
                else:
                    self._search_graph_data = EvaluationGraphData(self.controller.evaluation_history(),
                                                                 plies, boundary, tuple(engines))
            elif isinstance(self._search_graph_data, WinRateGraphData) and self._search_graph_data.perspective is not perspective:
                self._search_graph_data = replace(self._search_graph_data, perspective=perspective)
            self.search_panel.refresh_graph(self._search_graph_data)
        else:
            self._release_search_graph()

    def _can_show_game_result(self) -> bool:
        return (self.isVisible() and not self._closing_window and self._replay is None and self._analysis is None
                and self._replay_request is None and not self._match_dialog_active
                and not self._rematch_dialog_active and self.file_actions.dialog is None
                and QApplication.activeModalWidget() is None and self.controller.can_show_game_result())

    def _refresh_game_result_action(self) -> None:
        result = None if self._closing_window else self.controller.game_result
        key = result.key if result is not None else None
        if self._game_result_key != key:
            self._game_result_key = key
            self._restore_game_result_key = None
            self._result_display = _ResultDisplay.NEW
            self.file_actions.saves.observe_auto(key)
            if self._game_result_dialog is not None:
                self._game_result_dialog.hide()
                self._game_result_dialog.clear_result()
        if self._replay is not None:
            if self._result_display in (_ResultDisplay.NEW, _ResultDisplay.PENDING):
                self._result_display = _ResultDisplay.SKIPPED
            if self._game_result_dialog is not None:
                self._game_result_dialog.hide()

        available = self._can_show_game_result()
        self.game_result_action.setEnabled(available)
        if result is not None and self._game_result_dialog is not None and self._game_result_dialog.isVisible():
            self._update_game_result_dialog(result, available)
        if (available and key is not None
                and (self._result_display == _ResultDisplay.PENDING or self._restore_game_result_key == key)
                and self._queued_game_result_key is None):
            self._queued_game_result_key = key
            QTimer.singleShot(0, self, lambda: self._show_scheduled_game_result(key))

    def _on_game_result(self, result: GameResult) -> None:
        if not hasattr(self, "controller") or self.controller.game_result is not result:
            return
        self._refresh_game_result_action()
        if self._game_result_key == result.key and self._result_display == _ResultDisplay.NEW:
            self._result_display = (_ResultDisplay.PENDING if result.auto_display and result.interruption is None
                                    else _ResultDisplay.SKIPPED)
            if not self._closing_window:
                # 終局通知は対局更新中にも届く。更新を抜けてから表示条件を照合する。
                self._match_action_refresh.start(0)

    def _show_scheduled_game_result(self, key: tuple[int, int]) -> None:
        if self._queued_game_result_key != key:
            return
        self._queued_game_result_key = None
        result = self.controller.game_result
        if (result is not None and result.key == key and self._game_result_key == key
                and self._can_show_game_result()):
            if self._restore_game_result_key == key:
                self._present_game_result(result, self._result_display)
            elif self._result_display == _ResultDisplay.PENDING:
                self._present_game_result(result, _ResultDisplay.AUTO_SHOWN)
        self._refresh_game_result_action()

    def _show_game_result_from_menu(self) -> None:
        self._refresh_game_result_action()
        result = self.controller.game_result
        if result is not None and self._can_show_game_result():
            self._present_game_result(result, _ResultDisplay.MANUAL_SHOWN)

    def _present_game_result(self, result: GameResult, display: _ResultDisplay) -> None:
        if self._game_result_dialog is None:
            self._game_result_dialog = GameResultDialog(self)
            self._game_result_dialog.finished.connect(self._dismiss_game_result)
            self._game_result_dialog.replay_requested.connect(self._replay_from_result)
            self._game_result_dialog.undo_requested.connect(self._undo_from_result)
            self._game_result_dialog.new_game_requested.connect(self._new_game_from_result)
            self._game_result_dialog.save_details_requested.connect(self._autosave_details_from_result)
        dialog = self._game_result_dialog
        self._restore_game_result_key = None
        self._result_display = display
        dialog.set_game_result(result)
        self._update_game_result_dialog(result, True)
        dialog.show()
        if display == _ResultDisplay.MANUAL_SHOWN:
            dialog.raise_()
            dialog.activateWindow()

    def _dismiss_game_result(self) -> None:
        self._restore_game_result_key = None
        self._result_display = _ResultDisplay.DISMISSED

    def _suspend_game_result(self) -> None:
        dialog = self._game_result_dialog
        if dialog is not None and dialog.isVisible():
            self._restore_game_result_key = dialog.result_key
            dialog.hide()

    def _update_game_result_dialog(self, result: GameResult, available: bool) -> None:
        dialog = self._game_result_dialog
        dialog.set_actions(replay_unavailable=self._current_replay_unavailable(),
                           undo_unavailable=self.controller.terminal_undo_unavailable(),
                           available=available)
        save_state = self.file_actions.saves.auto_state(result.key)
        if not result.autosave_enabled:
            text = "無効"
        elif not result.autosave_eligible:
            text = f"保存対象外（{result.autosave_exclusion}）"
        else:
            text = _AUTOSAVE_TEXT.get(save_state, "状態を確認できません")
        dialog.set_autosave_status(text, can_open_details=available, failed=save_state is AutoSaveState.FAILED)

    def _result_action_available(self, key: tuple[int, int] | None) -> bool:
        dialog = self._game_result_dialog
        result = self.controller.game_result
        return (result is not None and result.key == key and dialog is not None and dialog.result_key == key
                and dialog.isVisible() and self._can_show_game_result())

    def _replay_from_result(self, key: tuple[int, int] | None) -> None:
        if self._result_action_available(key):
            self.request_current_replay()

    def _undo_from_result(self, key: tuple[int, int] | None) -> None:
        if self._result_action_available(key) and self.controller.terminal_undo_unavailable() is None:
            self._on_undo_clicked()

    def _new_game_from_result(self, key: tuple[int, int] | None) -> None:
        if self._result_action_available(key):
            self._on_match_clicked(expected_result=key)

    def _autosave_details_from_result(self, key: tuple[int, int] | None) -> None:
        if self._result_action_available(key) and self.file_actions.saves.auto_state(key) is AutoSaveState.FAILED:
            self._show_autosave_details(key=key)

    def _refresh_autosave_status(self) -> None:
        saves = self.file_actions.saves
        enabled = "有効" if self.controller.autosave_settings.enabled else "無効"
        text = (f"自動保存 {enabled} ｜ 保存中 {saves.auto_running}・待機 {saves.auto_waiting}"
                f" ｜ 成功 {saves.succeeded}・失敗 {saves.failed}・未保存 {saves.unsaved}")
        if self.controller.rematch_held_for_autosave:
            text += " ｜ 指し直し保留（保存待ち）"
        if self.exit_save_review:
            text += " ｜ 終了保留（未保存の確認）"
        elif self._closing_window:
            text += " ｜ 終了処理中"
        self.autosave_status.setText(text)
        self.autosave_status.setToolTip(text)

    def _autosave_changed(self) -> None:
        self.controller.resume_autosave_rematch()
        self._update_match_actions()
        if self._closing_window and self.exit_save_review and not (
            self.file_actions.dialog is not None or self.file_actions.saves.busy or self._exit_has_unsaved()
        ):
            self.exit_save_review = False
            self._close_retry.start(0)

    def _show_autosave_details(self, *, key: tuple[int, int] | None = None) -> None:
        if self._autosave_details is None:
            self._autosave_details = AutosaveDetailsDialog(self)
            self._autosave_details.destroyed.connect(self._clear_autosave_details)
        self._autosave_details.refresh()
        if key is not None:
            self._autosave_details.select_game(key)
        self._autosave_details.show()
        self._autosave_details.raise_()

    def _clear_autosave_details(self) -> None:
        self._autosave_details = None

    def autosave_exit_state(self) -> tuple:
        saves = self.file_actions.saves
        pending = saves.auto_running + saves.auto_waiting
        final = self.controller.can_autosave_interruption()
        if pending or final or saves.unsaved:
            return pending, final, saves.unsaved, saves.accepted, self.file_actions.saving is not None
        return ()

    def autosave_exit_message(self) -> str:
        pending, final, unsaved, _, manual = self.autosave_exit_state()
        text = (f"自動保存の未処理 {pending}件、手動保存 {int(manual)}件、保存できなかった棋譜 {unsaved}件です。"
                "\n保存を取り消して終了すると、未公開の棋譜が未保存になります。")
        if final:
            text += ("\n終了により現在局を中断します。「待って終了」では現在局を自動保存し、"
                     "「取り消して終了」では現在局も未保存になります。")
        return text

    def _exit_has_unsaved(self) -> bool:
        return bool(self.file_actions.saves.unsaved or self.file_actions.exit_failed_plan)

    def open_identity(self) -> tuple:
        return self._view_generation, self.controller.replay_identity

    def save_identity(self) -> tuple:
        return self._view_generation, self.controller.save_identity

    def _current_replay_unavailable(self) -> str | None:
        return self.file_actions._file_unavailable() or self._replay_unavailable(current_match=True)

    def request_current_replay(self) -> bool:
        if self._replay_request is not None or self.file_actions._file_unavailable() is not None:
            return False
        reason = self._current_replay_unavailable()
        if reason is not None:
            return self._reject_replay_request(reason)
        try:
            source = self.controller.capture_match_record()
        except Ki2SaveError as exc:
            return self._reject_replay_request(str(exc))
        return self._prepare_replay(source)

    def request_replay(self, source: Ki2LoadResult | PlacementLoadResult) -> bool:
        if self.file_actions._file_unavailable() is not None:
            return False
        return self._prepare_replay(source)

    def request_file_replay(self, path: Path) -> bool:
        if self.file_actions.open_unavailable() is not None:
            return False
        return self._prepare_replay(path)

    def _prepare_replay(self, source: ReplaySource | Path, *, analysis: _AnalysisOptions | None = None) -> bool:
        current_match = isinstance(source, (CapturedGameRecord, CapturedPlacementRecord))
        reason = self._replay_unavailable(current_match=current_match)
        identity = self.controller.replay_identity
        if (current_match and reason is None
                and identity[:2] != (source.match_id, source.series_id)):
            reason = "取得した棋譜が現在局と一致しません。"
        if reason is not None:
            return self._reject_replay_request(reason)
        if not self._confirm_discard_record_analysis():
            return False
        self._deferred_replay = None
        self._request_number += 1
        path = source if isinstance(source, Path) else None
        self._replay_request = _ReplayRequest(self._request_number, identity, current_match, self._view_generation, path, analysis)
        self._suspend_game_result()
        self._replay_preparation.prepare(self._request_number, source)
        text = "棋譜を読み込み、閲覧を準備しています。" if path is not None else "棋譜を準備しています。"
        self._show_replay_notice(text, preparing=True)
        return True

    def _replay_unavailable(self, *, current_match: bool) -> str | None:
        if self._analysis is not None or self._analysis_dialog_active:
            return "検討を終了してから棋譜を開いてください。"
        if self._closing_window or self._match_dialog_active or self._rematch_dialog_active:
            return "対局設定または終了の処理中は棋譜を開けません。"
        if self.record_analysis_controller.busy or self._record_io.busy:
            return "棋譜解析を閉じ、エンジンを回収してから棋譜を開いてください。"
        return self.controller.replay_unavailable(current_match=current_match)

    def _show_replay_notice(
        self, text: str, *, preparing: bool = False, button_text: str | None = None,
        cancel_action: Callable[[], object] | None = None, detail_action: Callable[[], object] | None = None,
        during_close: bool = False,
    ) -> None:
        if self._closing_window and not during_close:
            return
        self.replay_notice_label.setText(text)
        if button_text is None:
            button_text = "キャンセル" if preparing or self._replay_request else "閉じる"
        self._notice_action = cancel_action
        self._notice_detail = detail_action
        self.replay_notice_button.setText(button_text)
        self.replay_notice_button.setVisible(bool(button_text))
        self.replay_notice_detail_button.setVisible(detail_action is not None)
        self.replay_notice_progress.setVisible(preparing)
        self.move_list_widget.setMinimumHeight(self.NOTICE_MOVE_LIST_MIN_HEIGHT)
        self.replay_panel.move_list.setMinimumHeight(self.NOTICE_MOVE_LIST_MIN_HEIGHT)
        self.replay_notice.show()
        if self._compact:
            self.page_button.setToolTip(text)
            if preparing or button_text != "閉じる" or detail_action is not None:
                self._compact_page = "kifu"
                self._layout_window()

    def _on_notice_action(self) -> None:
        if self._notice_action is not None:
            self._notice_action()
        else:
            reading_file = self._replay_request is not None and self._replay_request.path is not None
            self._cancel_replay_request()
            if reading_file:
                self._show_replay_notice("棋譜の読み込みを取り消しました。")

    def _on_notice_detail(self) -> None:
        if self._notice_detail is not None:
            self._notice_detail()

    def _hide_replay_notice(self) -> None:
        self._notice_action = None
        self._notice_detail = None
        self.replay_notice.hide()
        self.move_list_widget.setMinimumHeight(self.LIVE_MOVE_LIST_MIN_HEIGHT)
        self.replay_panel.move_list.setMinimumHeight(self.replay_panel.MOVE_LIST_MIN_HEIGHT)

    def _cancel_replay_request(self) -> None:
        self._replay_request = None
        self._deferred_replay = None
        self._replay_preparation.cancel()
        if self.file_actions.saving is None:
            self._hide_replay_notice()
        self._update_match_actions()

    def resume_deferred_replay(self) -> None:
        if self._deferred_replay is not None:
            completion, self._deferred_replay = self._deferred_replay, None
            self._on_replay_prepared(*completion)

    def _reject_replay_request(self, reason: str) -> bool:
        self._cancel_replay_request()
        self._show_replay_notice(reason)
        return False

    def _on_replay_prepared(
        self, number: int, prepared: PreparedReplay | None, error: Exception | None,
    ) -> None:
        request = self._replay_request
        if request is None or number != request.number:
            return
        if self.file_actions.dialog == "open":
            self._deferred_replay = number, prepared, error
            return
        self._replay_request = None
        self._hide_replay_notice()
        reason = self._replay_unavailable(current_match=request.current_match)
        if reason is None and (request.identity != self.controller.replay_identity
                               or request.view_generation != self._view_generation):
            reason = "対局状態が変わったため、準備済みの棋譜を表示できません。"
        if reason is not None:
            self._show_replay_notice(reason)
        elif error is not None:
            if request.path is not None and not isinstance(error, (ReplayCancelled, Ki2ReadCancelled)):
                self.file_actions._error("棋譜を読み込めません", error, request.path)
            elif not isinstance(error, ReplayCancelled):
                self._show_replay_notice(f"棋譜を準備できませんでした。\n{error}")
        elif prepared is not None:
            session = ReplaySession(prepared, prepared.total_plies if request.current_match else 0)
            if request.analysis is not None:
                self._enter_analysis(session, request.analysis)
            else:
                self._enter_replay(session)
            if request.path is not None and isinstance(prepared.source, (Ki2LoadResult, PlacementLoadResult)):
                self.file_actions.opened(prepared.source, request.path)
        self._update_match_actions()

    def _enter_replay(self, session: ReplaySession) -> None:
        self._close_record_analysis(discard_confirmed=True)
        self._restore_game_result_key = None
        self._view_generation += 1
        if self._replay is None:
            self._live_last_move = self.board_widget.last_move
            self.clock_timer.stop()
            self.controller.set_replay_active(True)
            self.board_display_group.set_input_enabled(False)
            self.board_widget.clear_selection()
            self._update_hand_selection(None, None)
            self._hide_promotion_buttons()
        self._replay = session
        self._compact_page = "board"
        self._layout_window()
        self.replay_panel.show_record(session)
        self._right_pages.setCurrentWidget(self.replay_panel)
        self._redraw_replay()
        self.replay_panel.move_list.setFocus()
        self._update_match_actions()

    def seek_replay(self, ply: int) -> None:
        if self._analysis is None and self._replay is not None and not self._closing_window and self._replay.seek(ply):
            self._redraw_replay()

    def _redraw_replay(self) -> None:
        session = self._replay
        if session is None:
            return
        frame = session.frame
        self.board_widget.set_board(frame.board_for_display(), debug=False)
        self.board_display_group.set_hands(frame.hands_for_display())
        self.board_display_group.set_turn_side(frame.side_to_move)
        self.board_widget.set_last_move(session.last_move)
        self.replay_panel.show_ply(session)
        if self._record_panel_active:
            self.record_analysis_panel.select_ply(session.ply)
        self._update_header()

    def replay_source(self) -> ReplaySource | None:
        if self._analysis is not None:
            return self._analysis.session.source
        return self._replay.prepared.source if self._replay is not None else None

    def leave_replay(self, *, discard_confirmed: bool = False) -> None:
        if self._analysis is not None or self._record_io.busy:
            return
        self._cancel_replay_request()
        if self._replay is None:
            return
        if not self._close_record_analysis(discard_confirmed=discard_confirmed):
            return
        self._view_generation += 1
        self._replay = None
        self._compact_page = "board"
        self._right_pages.setCurrentIndex(0)
        self.replay_panel.clear_record()
        self.controller.restore_live_presentation()
        self.board_widget.set_last_move(self._live_last_move)
        self._live_last_move = None
        self.board_display_group.set_input_enabled(True)
        self.controller.set_replay_active(False)
        self.clock_label.setText(self.controller.get_clock_display_text())
        self.clock_timer.start()
        self._update_match_actions()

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
        if self._replay is not None or self._analysis is not None or self._closing_window:
            return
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

    def _can_show_record_analysis(self) -> bool:
        return (self._replay is not None and self._analysis is None and not self._analysis_dialog_active
                and not self.analysis_controller.busy and not self._closing_window and self._replay_request is None
                and self.file_actions._file_unavailable() is None
                and (self._record_panel_active or not self.record_analysis_controller.busy))

    @property
    def record_analysis_panel(self) -> RecordAnalysisPanel:
        if self._record_analysis_panel is None:
            panel = RecordAnalysisPanel()
            panel.setParent(self)
            panel.hide()
            panel.start_requested.connect(self._start_record_analysis)
            panel.stop_requested.connect(self.record_analysis_controller.stop)
            panel.resume_requested.connect(self._resume_record_analysis)
            panel.close_requested.connect(self._close_record_analysis)
            panel.study_requested.connect(self.request_analysis)
            panel.seek_requested.connect(self.seek_replay)
            panel.save_requested.connect(self._save_record_analysis)
            panel.load_requested.connect(self._load_record_analysis)
            panel.cancel_io_requested.connect(self._record_io.cancel)
            self._record_analysis_panel = panel
        return self._record_analysis_panel

    def show_record_analysis(self) -> bool:
        if not self._can_show_record_analysis() or QApplication.activeModalWidget() is not None:
            return False
        if not self._record_panel_active:
            self._record_panel_active = True
            self._swap_bottom_panel(self.record_analysis_panel)
            self.record_analysis_panel.select_ply(self._replay.ply)
            self._record_analysis_changed()
        elif self._compact:
            self._compact_page = "panel"
            self._layout_window()
        self.record_analysis_panel.start_button.setFocus()
        return True

    def _start_record_analysis(self) -> bool:
        batch = self.record_analysis_controller
        replay = self._replay
        if (not self._record_panel_active or not self._can_show_record_analysis() or batch.busy or self._record_io.busy
                or batch.state not in (RecordAnalysisState.IDLE, RecordAnalysisState.COMPLETE, RecordAnalysisState.FAILED)
                or QApplication.activeModalWidget() is not None):
            return False
        default_engine, _ = load_analysis_settings(self.file_actions.dialogs.settings)
        options = self._record_options or (default_engine, AnalysisSearchSettings())
        dialog = RecordAnalysisSettingsDialog(self, replay, *options)
        self._analysis_dialog_active = True
        self._update_match_actions()
        try:
            dialog.exec()
            selected, selection = dialog.selection, dialog.range
        finally:
            self._analysis_dialog_active = False
            dialog.deleteLater()
            self._update_match_actions()
        if selected is None or replay is not self._replay or not self._can_show_record_analysis():
            return False
        if not self._confirm_discard_record_analysis():
            return False
        if batch.state is not RecordAnalysisState.IDLE:
            batch.close()
        self._record_saved = None
        engine, settings = selected
        self._record_options = selected
        return batch.open(replay.prepared, engine, selection=selection, settings=settings)

    def _close_record_analysis(self, *, discard_confirmed: bool = False) -> bool:
        if not self._record_panel_active:
            return True
        if (self._record_io.busy or self._record_load is not None
                or (not discard_confirmed and not self._confirm_discard_record_analysis())):
            return False
        self._record_panel_active = False
        self._record_study = None
        self._record_saved = None
        self.record_analysis_panel.suspend()
        self._swap_bottom_panel(self.search_panel)
        self.record_analysis_controller.close()
        self._update_match_actions()
        return True

    def _record_analysis_saved(self) -> bool:
        analysis = self.record_analysis_controller.analysis
        saved = self._record_saved
        return analysis is not None and saved is not None and saved[0] is analysis and saved[1] == analysis.revision

    def _confirm_discard_record_analysis(self) -> bool:
        analysis = self.record_analysis_controller.analysis
        if analysis is None or not analysis.processed_count or self._record_analysis_saved():
            return True
        with self.file_actions._using_dialog("analysis_discard"):
            return self.file_actions.dialogs.confirm("未保存の解析結果", "未保存の棋譜解析結果を破棄しますか？", "破棄する")

    def _can_use_record_files(self) -> bool:
        return (self._record_panel_active and self._can_show_record_analysis() and not self._record_io.busy
                and self._record_load is None and self._record_study is None
                and self.record_analysis_controller.state in (
                    RecordAnalysisState.IDLE, RecordAnalysisState.PAUSED,
                    RecordAnalysisState.FAILED, RecordAnalysisState.COMPLETE,
                ))

    def _choose_record_file(self, *, save: bool) -> Path | None:
        saved = self._record_saved
        origin = getattr(self._replay.prepared.source, "file_source", None)
        proposed = saved[2] if saved is not None else (
            origin.path.with_suffix(".analysis.json") if origin is not None else Path("棋譜解析.analysis.json")
        )
        with self.file_actions._using_dialog("analysis_file"):
            if save:
                name, _ = QFileDialog.getSaveFileName(self, "解析結果を保存", str(proposed), "棋譜解析結果 (*.json)",
                                                      options=QFileDialog.Option.DontConfirmOverwrite)
            else:
                name, _ = QFileDialog.getOpenFileName(self, "解析結果を読み込む", str(proposed), "棋譜解析結果 (*.json)")
        if not name:
            return None
        selected = Path(name).absolute()
        return selected.with_suffix(".json") if save and not selected.suffix else selected

    def _save_record_analysis(self) -> None:
        batch = self.record_analysis_controller
        analysis = batch.analysis
        if analysis is None or not self._can_use_record_files():
            return
        path = self._choose_record_file(save=True)
        if path is None or batch.analysis is not analysis or not self._can_use_record_files():
            return
        try:
            expected = inspect_target(path)
        except OSError as exc:
            self._record_file_error(exc, path, "解析結果を保存できません")
            return
        if expected is not None:
            with self.file_actions._using_dialog("analysis_overwrite"):
                if not self.file_actions.dialogs.confirm("解析結果の上書き", f"{path.name} を置き換えますか？", "上書きする"):
                    return
        self._record_io.save(path, RecordAnalysisArchive(analysis, batch.archive_engine), expected)
        self._record_analysis_changed()

    def _load_record_analysis(self) -> None:
        replay = self._replay
        if replay is None or not self._can_use_record_files():
            return
        path = self._choose_record_file(save=False)
        if path is None or replay is not self._replay or not self._can_use_record_files():
            return
        self._record_io.load(path, replay.prepared)
        self._record_analysis_changed()

    def _record_file_error(self, error: Exception, path: Path, title: str) -> None:
        with self.file_actions._using_dialog("analysis_file_error"):
            self.file_actions._error(title, error, path)

    def _matches_record_load(self, archive: RecordAnalysisArchive) -> bool:
        return self._replay is not None and self._replay.prepared is archive.analysis.prepared

    def _record_file_finished(self, operation, path, archive, error) -> None:
        if isinstance(error, ReplayCancelled):
            self.statusBar().showMessage("解析結果のファイル処理を取り消しました。", 4000)
        elif error is not None:
            title = "解析結果を保存できません" if operation == "save" else "解析結果を読み込めません"
            self._record_file_error(error, path, title)
        elif operation == "save":
            self._record_saved = archive.analysis, archive.revision, path
        elif (self._matches_record_load(archive) and self._confirm_discard_record_analysis()
              and self._matches_record_load(archive)):
            self._record_load = path, archive
            self.record_analysis_controller.close()
        self._record_analysis_changed()

    def _choose_record_resume_engine(self) -> AnalysisEngine | None:
        previous = self._record_options[0].path if self._record_options is not None else ""
        with self.file_actions._using_dialog("analysis_engine_match"):
            path, _ = QFileDialog.getOpenFileName(self, "保存時と同じエンジンを選択", previous,
                                                  "実行ファイル (*.exe);;すべてのファイル (*)")
        return AnalysisEngine(str(Path(path).absolute())) if path else None

    def _resume_record_analysis(self) -> None:
        batch = self.record_analysis_controller
        if not self._can_use_record_files() or not batch.can_resume:
            return
        if batch.analysis is not None and batch.analysis.has_experimental_wdl():
            with self.file_actions._using_dialog("analysis_experimental_resume"):
                if not self.file_actions.dialogs.confirm(
                    "試験値を含む解析の再開", "保存済みの試験値を保持し、残りの局面は通常の棋譜解析で続けます。",
                    "通常解析で再開",
                ):
                    return
        if batch.needs_engine_choice:
            selected = self._choose_record_resume_engine()
            if selected is not None and self._can_use_record_files():
                batch.resume(selected)
        else:
            batch.resume()

    def _record_analysis_changed(self) -> None:
        if self._closing_window:
            return
        batch = self.record_analysis_controller
        if self._record_load is not None and batch.state is RecordAnalysisState.IDLE:
            (path, archive), self._record_load = self._record_load, None
            if self._matches_record_load(archive):
                self._record_saved = archive.analysis, archive.revision, path
                batch.restore(archive.analysis, archive.engine)
        if self._record_study is not None and not batch.busy:
            (replay, ply, options), self._record_study = self._record_study, None
            if replay is self._replay and self._can_open_analysis():
                self.seek_replay(ply)
                self._enter_analysis(replay, options)
        if (self._record_panel_active and self._analysis is None) or batch.state is RecordAnalysisState.IDLE:
            panel = self.record_analysis_panel
            file_busy = self._record_io.busy or self._record_load is not None
            panel.refresh(batch, can_study=self._can_open_analysis(allow_record_stop=True), file_busy=file_busy)
            status = "ファイル処理中…" if file_busy else "解析結果は別のJSONに保存できます"
            if not file_busy and batch.analysis is not None:
                status = "保存済み" if self._record_analysis_saved() else "未保存"
                if batch.state is RecordAnalysisState.COMPLETE:
                    status += "　解析完了"
                elif batch.state in (RecordAnalysisState.PAUSED, RecordAnalysisState.FAILED):
                    if batch.needs_engine_choice and batch.can_resume:
                        status += "　途中結果・閲覧専用（同一エンジンを照合して再開）"
                    else:
                        status += "　途中結果・再開可能" if batch.can_resume else "　途中結果・閲覧専用"
                if self._record_analysis_saved():
                    status += f"　{self._record_saved[2].name}"
                if batch.restored:
                    status += "　プロセス再起動後は探索キャッシュの違いで評価値が変動することがあります。"
            can_use = self._can_use_record_files()
            panel.set_archive_status(status, can_save=can_use and batch.analysis is not None,
                                     can_load=can_use, busy=file_busy)
        self._update_match_actions()

    def _can_open_analysis(self, *, allow_record_stop: bool = False) -> bool:
        return (self._analysis is None and not self.analysis_controller.busy and not self._analysis_dialog_active
                and not self._record_io.busy and self._record_load is None
                and self._record_study is None and (not self.record_analysis_controller.busy
                    or (allow_record_stop and self._record_panel_active))
                and self.file_actions._file_unavailable() is None and self._replay_request is None
                and not self._replay_preparation.busy and self.controller.replay_unavailable() is None)

    def _choose_analysis_settings(self, options: _AnalysisOptions) -> _AnalysisOptions | None:
        dialog = AnalysisSettingsDialog(self, *options)
        self._analysis_dialog_active = True
        self._update_match_actions()
        try:
            dialog.exec()
            return dialog.selection
        finally:
            dialog.deleteLater()
            self._analysis_dialog_active = False
            self._update_match_actions()

    def request_analysis(self) -> bool:
        if not self._can_open_analysis(allow_record_stop=True) or QApplication.activeModalWidget() is not None:
            return False
        options = self._choose_analysis_settings(load_analysis_settings(self.file_actions.dialogs.settings))
        if options is None or not self._can_open_analysis(allow_record_stop=True):
            return False
        if self._replay is not None:
            if self._record_panel_active and self.record_analysis_controller.busy:
                self._record_study = self._replay, self._replay.ply, options
                self.record_analysis_controller.stop(release_engine=True)
                return True
            return self._enter_analysis(self._replay, options)
        if self.controller.is_ended():
            try:
                source = self.controller.capture_match_record()
            except Ki2SaveError as exc:
                return self._reject_replay_request(str(exc))
            return self._prepare_replay(source, analysis=options)
        return self._enter_analysis(None, options)

    def _enter_analysis(self, replay: ReplaySession | None, options: _AnalysisOptions) -> bool:
        study = AnalysisStudy(self.analysis_controller, replay)
        if not study.open(*options):
            return False
        self._analysis = study
        self._analysis_options = options
        self._analysis_variation = False
        self._view_generation += 1
        self._hide_replay_notice()
        self._suspend_game_result()
        self.controller.set_replay_active(True)
        self.clock_timer.stop()
        self._analysis_live_last_move = self.board_widget.last_move
        self.replay_panel.set_navigation_enabled(False)
        self.analysis_navigation.show_record(replay)
        self.analysis_navigation.show_position(study, variation_active=False, ending=False)
        self._right_pages.setCurrentWidget(self.analysis_navigation)
        if self._record_panel_active:
            self.record_analysis_panel.suspend()
        self._swap_bottom_panel(self.analysis_panel)
        store_analysis_settings(self.file_actions.dialogs.settings, *options)
        self._redraw_analysis()
        self.analysis_navigation.move_list.setFocus()
        self._update_match_actions()
        return True

    def _swap_bottom_panel(self, new: QWidget) -> None:
        old = self.search_splitter.widget(1)
        self._remember_split()
        self.search_panel.page_hidden = False
        old.hide()
        self.search_splitter.replaceWidget(1, new)
        old.setParent(self)
        new.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._layout_window()
        if self._compact and new is not self.search_panel:
            self._compact_page = "panel"
            self._layout_window()

    def _configure_analysis(self) -> None:
        if self._analysis is None or self._analysis_options is None or self._analysis_leaving:
            return
        options = self._choose_analysis_settings(self._analysis_options)
        if options is not None and self._analysis is not None and not self._analysis_leaving:
            self._analysis_options = options
            store_analysis_settings(self.file_actions.dialogs.settings, *options)
            self.analysis_controller.configure(*options)
            self._refresh_analysis_panel()

    def _refresh_analysis_panel(self) -> None:
        study = self._analysis
        if study is None or self._analysis_options is None:
            return
        engine = self.analysis_controller
        result = study.result()
        self.analysis_panel.refresh(
            result.update.snapshot if result is not None else None, engine.state, engine.capabilities,
            self._analysis_options[1].multipv, previewing=study.preview is not None, ending=self._analysis_leaving,
            automatic=engine.auto_search, blocked=study.session.availability().reason, error=engine.error,
        )

    def _redraw_analysis(self) -> None:
        study = self._analysis
        if study is None or self._analysis_leaving:
            return
        self._analysis_input.clear()
        view = study.preview.position_at(study.preview_ply) if study.preview is not None else study.session.current.position
        self.board_widget.set_board(dict(view.board), debug=False)
        self.board_display_group.set_hands({"black": dict(view.black_hand), "white": dict(view.white_hand)})
        self.board_display_group.set_turn_side(view.side_to_move)
        self.board_widget.set_last_move(view.previous_move)
        self.board_display_group.set_input_enabled(study.preview is None)
        self.analysis_navigation.show_position(study, self._analysis_variation, ending=False)
        self._refresh_analysis_panel()
        self._update_header()

    def _seek_analysis(self, mode: str, ply: int) -> None:
        study = self._analysis
        if study is None or self._analysis_leaving:
            return
        if mode == "PV":
            study.seek_preview(ply)
        elif mode == "仮手順":
            self._analysis_variation = True
            if not study.session.seek_variation(ply):
                study.leave_preview()
        else:
            self._analysis_variation = False
            if not study.session.select_record_ply(ply):
                study.leave_preview()
        self._redraw_analysis()

    def _analysis_range(self) -> tuple[str, int, int]:
        study = self._analysis
        assert study is not None
        if study.preview is not None:
            return "PV", study.preview_ply, len(study.preview.steps)
        if self._analysis_variation:
            return "仮手順", study.session.current.variation_ply, len(study.session.variation)
        return "元棋譜", study.session.record_ply, study.session.record_plies

    def _step_analysis(self, delta: int) -> None:
        if self._analysis is not None and not self._analysis_leaving:
            mode, ply, total = self._analysis_range()
            if 0 <= ply + delta <= total:
                self._seek_analysis(mode, ply + delta)

    def _analysis_endpoint(self, last: bool) -> None:
        if self._analysis is not None and not self._analysis_leaving:
            mode, _, total = self._analysis_range()
            self._seek_analysis(mode, total if last else 0)

    def _return_analysis_record(self) -> None:
        if self._analysis is not None:
            self._seek_analysis("元棋譜", self._analysis.session.record_ply)

    def _preview_analysis_pv(self, rank: int, snapshot: SearchSnapshot) -> None:
        if self._analysis is not None and not self._analysis_leaving and self._analysis.select_pv(rank, displayed=snapshot):
            self._redraw_analysis()

    def _adopt_analysis_pv(self) -> None:
        if self._analysis is not None and not self._analysis_leaving and self._analysis.adopt_preview_position():
            self._analysis_variation = True
            self._redraw_analysis()

    def _start_analysis(self) -> None:
        if self._analysis is not None and not self._analysis_leaving and self._analysis.start():
            self._redraw_analysis()

    def _stop_analysis(self) -> None:
        if self._analysis is not None and not self._analysis_leaving:
            self._analysis.stop()
            self._refresh_analysis_panel()

    def _analysis_input_position(self) -> Position | None:
        if self._analysis is None or self._analysis_leaving or self._analysis.preview is not None or self._closing_window:
            return None
        return self._analysis.session.current.position.to_position()

    def _apply_analysis_move(self, move: Move) -> bool:
        if self._analysis is None or self._analysis_leaving or not self._analysis.session.apply_move(move):
            return False
        self._analysis_variation = True
        self._redraw_analysis()
        return True

    def _draw_analysis_selection(self, square: str | None, targets: tuple[str, ...], piece: str | None) -> None:
        self.board_widget.set_selected_square(square)
        self.board_widget.set_legal_target_squares(targets)
        side = self._analysis.session.current.position.side_to_move if self._analysis is not None else None
        self._update_hand_selection(side, piece)

    def _show_analysis_promotion(self, square: str | None) -> None:
        if square is None:
            self._hide_promotion_buttons()
        else:
            self._promotion_square = square
            self._reposition_promotion_widget()

    def _choose_promotion(self, promote: bool) -> None:
        if self._analysis is not None:
            self._analysis_input.choose_promotion(promote)
        else:
            self.controller.handle_promotion_choice(promote)

    def leave_analysis(self) -> None:
        if self._analysis is None or self._analysis_leaving:
            return
        self._analysis_leaving = True
        self.board_display_group.set_input_enabled(False)
        self._analysis_input.clear()
        self.analysis_navigation.show_position(self._analysis, self._analysis_variation, ending=True)
        self._analysis.close()
        if not self.analysis_controller.busy:
            self._finish_analysis_exit()

    def _analysis_state_changed(self, state: AnalysisState) -> None:
        if self._closing_window or self._analysis is None:
            return
        if self._analysis_leaving and state is AnalysisState.IDLE:
            self._finish_analysis_exit()
        else:
            self._refresh_analysis_panel()

    def _finish_analysis_exit(self) -> None:
        if self._analysis is None or self._closing_window:
            return
        self._view_generation += 1
        self._analysis = None
        self._analysis_options = None
        self._analysis_leaving = False
        self.analysis_navigation.clear_session()
        if self._record_panel_active:
            self._swap_bottom_panel(self.record_analysis_panel)
            self._record_analysis_changed()
        else:
            self._swap_bottom_panel(self.search_panel)
        self.analysis_panel.clear()
        if self._replay is not None:
            self._right_pages.setCurrentWidget(self.replay_panel)
            self._redraw_replay()
            self.replay_panel.set_navigation_enabled(True)
            self.replay_panel.move_list.setFocus()
        else:
            self._right_pages.setCurrentIndex(0)
            self.controller.restore_live_presentation()
            self.board_widget.set_last_move(self._analysis_live_last_move)
            self.controller.set_replay_active(False)
            self.board_display_group.set_input_enabled(True)
            self.clock_timer.start()
        self._analysis_live_last_move = None
        self._update_match_actions()
        self._refresh_search_panel()

    def closeEvent(self, event: QCloseEvent) -> None:
        saves = self.file_actions.saves
        record_panel = self._record_analysis_panel
        if not self._closing_window:
            if (self._match_dialog_active or self._analysis_dialog_active or self._record_io.busy or self._record_load is not None
                    or self.file_actions.dialog is not None):
                event.ignore()
                if self._record_io.busy:
                    self.statusBar().showMessage("解析結果のファイル処理を完了するか取り消してから終了してください。", 4500)
                return
            if not self._confirm_discard_record_analysis() or not self.file_actions.may_close():
                event.ignore()
                return
            preserve_unstarted = (self._replay is not None or self._replay_request is not None
                                  or self._analysis is not None or self.analysis_controller.is_open)
            self._closing_window = True
            self.debug_window.begin_shutdown()
            self._close_discard = self.file_actions._exit_mode == "cancel"
            self.clock_timer.stop()
            self._search_timer.stop()
            self.search_panel.shutdown()
            self.analysis_panel.shutdown()
            if record_panel is not None:
                record_panel.shutdown()
            self._record_study = None
            self._record_io.shutdown()
            self.record_analysis_controller.close()
            if self._analysis is not None:
                self._analysis.close()
                self.analysis_navigation.clear_session()
            self.analysis_controller.close()
            self._match_action_refresh.stop()
            self._cancel_replay_request()
            self._replay = None
            self.replay_panel.clear_record()
            self._replay_preparation.shutdown()
            # Interrupting the live match can submit one last autosave.
            self.controller.drain_ai_turns(preserve_unstarted=preserve_unstarted)
            self.clock_label.setText(self.controller.get_clock_display_text())
            saves.seal(discard=self._close_discard)
            self._update_match_actions()
        elif self.exit_save_review and not self._close_discard and self._exit_has_unsaved():
            if self.file_actions.dialog is not None:
                event.ignore()
                return
            with self.file_actions._using_dialog("exit_review"):
                discard = self.file_actions.dialogs.confirm(
                    "未保存の棋譜", "未保存の棋譜を残して終了しますか？ 公開済みファイルは維持されます。",
                    "未保存を承認して終了",
                )
            if discard:
                self._close_discard = True
                saves.seal(discard=True)
            elif self._exit_has_unsaved():
                event.ignore()
                return

        if (self.controller.drain_ai_turns() or self._replay_preparation.busy or self.search_panel.busy
                or self.analysis_controller.busy or self.analysis_panel.busy
                or self.record_analysis_controller.busy or (record_panel is not None and record_panel.busy)
                or saves.busy or self.debug_window.export_busy):
            event.ignore()
            if not self._close_retry.isActive():
                self._close_retry.start(50)
            return
        self._close_retry.stop()
        if self._exit_has_unsaved() and not self._close_discard:
            self.exit_save_review = True
            self._refresh_autosave_status()
            self._show_autosave_details()
            event.ignore()
            return
        saves.worker.shutdown()
        if self._autosave_details is not None:
            self._autosave_details.close()
        if self._game_result_dialog is not None:
            self._game_result_dialog.deleteLater()
            self._game_result_dialog = None
        self.debug_window.shutdown()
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

    def _confirm_rematch(self, status, method) -> bool | None:
        self._rematch_dialog_active = True
        self._update_match_actions()
        try:
            approved = QMessageBox.question(
                self, "指し直しの確認", f"{status}\n{method.value}を開始しますか？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            ) == QMessageBox.StandardButton.Yes
            if not approved:
                return False
            if not self._confirm_autosave_capacity(self.controller.autosave_settings.enabled):
                return None
            return True
        finally:
            self._rematch_dialog_active = False
            self._update_match_actions()

    def _on_match_clicked(self, *, expected_result: tuple[int, int] | None = None) -> None:
        if (self._analysis is not None or self._closing_window or self._match_dialog_active or self._rematch_dialog_active
                or self.record_analysis_controller.busy or self._record_io.busy
                or self.file_actions.dialog or QApplication.activeModalWidget() is not None):
            return
        self._match_dialog_active = True
        self._suspend_game_result()
        self._update_match_actions()
        dialog = self.match_setting_dialog
        try:
            preferences = self.file_actions.dialogs.settings
            dialog.load_autosave_settings(load_autosave_preferences(preferences))
            dialog.load_ai_move_min_ms(load_ai_move_min_ms(preferences))
            dialog.show_game_result_check.setChecked(load_show_game_result(preferences))
            dialog.reset_experimental_wdl()
            dialog.begin_edit()
            if dialog.exec():
                settings = dialog.get_settings()
                next_autosave = settings.get("autosave", AutosaveSettings())
                if not isinstance(next_autosave, AutosaveSettings):
                    raise ValueError("自動保存設定が不正です。")
                if not self._confirm_autosave_capacity(next_autosave.enabled or self.controller.can_autosave_interruption()):
                    return
                result = self.controller.game_result
                if expected_result is not None and (
                    result is None or result.key != expected_result or not self.controller.can_show_game_result()
                ):
                    return
                if not self._confirm_discard_record_analysis():
                    return

                def accepted() -> None:
                    self.leave_replay(discard_confirmed=True)
                    if "ai_move_min_ms" in settings:
                        store_ai_move_min_ms(preferences, settings["ai_move_min_ms"])
                    if "show_game_result" in settings:
                        store_show_game_result(preferences, settings["show_game_result"])
                    if dialog.autosave_to_remember is not None:
                        store_autosave_preferences(preferences, dialog.autosave_to_remember)
                    dialog.commit_edit()

                manifest = dialog.experimental_manifest
                if manifest is None:
                    self.controller.new_game_from_settings(settings, on_accepted=accepted)
                else:
                    self.controller.new_game_from_settings(
                        settings, on_accepted=accepted, experimental_manifest=manifest,
                        experimental_consent=dialog.experimental_wdl_check.isChecked(),
                    )
        except ValueError as exc:
            self._show_replay_notice(f"対局設定を適用できませんでした。\n{exc}")
        finally:
            dialog.discard_edit()
            dialog.reset_experimental_wdl()
            self._match_dialog_active = False
            self._update_match_actions()

    def _confirm_autosave_capacity(self, needs_slot: bool) -> bool:
        if not needs_slot or self.file_actions.saves.normal_count < AUTOSAVE_LIMIT:
            return True
        return self.file_actions.dialogs.confirm(
            "自動保存の待機枠が満杯です",
            "今進めると、中断する局や次に終局する局の棋譜を自動保存できない場合があります。"
            "\n戻るを選ぶと、保存を待ってから再度操作できます。",
            "未保存の可能性を承知して進める",
        )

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
