from __future__ import annotations

from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from stat import S_ISDIR
from threading import Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from source.controller.end_settings import Adjudication, EndSettings
from source.controller.match_controller import AI_MOVE_MIN_MS_VALUES
from source.gui.ai_move_preferences import DEFAULT_AI_MOVE_MIN_MS
from source.gui.kifu_dialogs import KifuDialogs
from source.kifu.autosave import AutosaveSettings, BASIC_APPROVAL_VERSION
from source.kifu.ki2_writer import Ki2OutputFormat
from source.engine.experimental_wdl import (
    EXPERIMENTAL_CONDITIONS, REFERENCE_CONDITIONS, ExperimentalWDLManifest, load_experimental_manifest,
)
from source.engine.search_limits import (
    DEFAULT_SEARCH_RESPONSE_LIMIT_MINUTES,
    FIXED_WORK_MODES,
    MAX_SEARCH_RESPONSE_LIMIT_MINUTES,
    MIN_SEARCH_RESPONSE_LIMIT_MINUTES,
    MS_PER_MINUTE,
    SEARCH_MODE_LABELS,
    SEARCH_VALUE_LIMITS,
    SearchMode,
    SearchSettings,
    validate_search_settings,
)


class MatchSettingDialog(QDialog):
    """将棋所風の対局設定ダイアログ。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

        self.setWindowTitle("対局")
        self.resize(1100, 620)

        self._autosave_defaults = AutosaveSettings()
        self._match_autosave = self._autosave_defaults
        self.autosave_to_remember: AutosaveSettings | None = None
        self._experimental_manifest: ExperimentalWDLManifest | None = None
        self._directory_check: Future | None = None
        self._directory_choice: AutosaveSettings | None = None
        self._directory_timer = QTimer(self)
        self._directory_timer.setInterval(20)
        self._directory_timer.timeout.connect(self._directory_checked)
        self._setup_ui()
        self._connect_signals()
        self._refresh_enabled_state()

    def _setup_ui(self) -> None:
        root_layout = QVBoxLayout()
        self.setLayout(root_layout)

        scroll_area = QScrollArea()
        self._settings_scroll_area = scroll_area
        scroll_area.setWidgetResizable(True)

        scroll_content = QWidget()
        scroll_area.setWidget(scroll_content)

        main_layout = QHBoxLayout()
        scroll_content.setLayout(main_layout)

        root_layout.addWidget(scroll_area)

        left_layout = QVBoxLayout()
        right_layout = QVBoxLayout()

        main_layout.addLayout(left_layout, stretch=1)
        main_layout.addLayout(right_layout, stretch=1)

        left_layout.addWidget(self._create_black_group())
        left_layout.addWidget(self._create_white_group())
        left_layout.addWidget(self._create_search_group())
        left_layout.addWidget(self._create_experimental_group())
        left_layout.addWidget(self._create_start_position_group())
        left_layout.addWidget(self._create_kifu_save_group())
        left_layout.addStretch()

        right_layout.addWidget(self._create_time_group())
        right_layout.addWidget(self._create_end_group())
        right_layout.addWidget(self._create_match_option_group())
        right_layout.addWidget(self._create_continuous_group())
        right_layout.addStretch()

        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )

        start_button = button_box.button(QDialogButtonBox.StandardButton.Ok)
        self._start_button = start_button
        cancel_button = button_box.button(QDialogButtonBox.StandardButton.Cancel)

        if start_button is not None:
            start_button.setText("Start")

        if cancel_button is not None:
            cancel_button.setText("Cancel")

        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        root_layout.addWidget(button_box)

    # =========================
    # 左側
    # =========================

    def _create_black_group(self) -> QGroupBox:
        group = QGroupBox("先手／下手")
        layout = QGridLayout()
        group.setLayout(layout)

        self.black_human_radio = QRadioButton("人間")
        self.black_engine_radio = QRadioButton("エンジン")
        self.black_engine_radio.setChecked(True)

        self.black_name_label = QLabel("名前")
        self.black_name_edit = QLineEdit()

        self.black_engine_combo = QComboBox()
        self.black_engine_combo.setEditable(True)
        self.black_engine_combo.addItem("")

        self.black_engine_button = QPushButton("エンジン設定...")

        layout.addWidget(self.black_human_radio, 0, 0)
        layout.addWidget(self.black_name_label, 0, 1)
        layout.addWidget(self.black_name_edit, 0, 2, 1, 2)

        layout.addWidget(self.black_engine_radio, 1, 0)
        layout.addWidget(self.black_engine_combo, 1, 1, 1, 2)
        layout.addWidget(self.black_engine_button, 1, 3)

        return group

    def _create_white_group(self) -> QGroupBox:
        group = QGroupBox("後手／上手")
        layout = QGridLayout()
        group.setLayout(layout)

        self.white_human_radio = QRadioButton("人間")
        self.white_engine_radio = QRadioButton("エンジン")
        self.white_engine_radio.setChecked(True)

        self.white_name_label = QLabel("名前")
        self.white_name_edit = QLineEdit()

        self.white_engine_combo = QComboBox()
        self.white_engine_combo.setEditable(True)
        self.white_engine_combo.addItem("")

        self.white_engine_button = QPushButton("エンジン設定...")

        layout.addWidget(self.white_human_radio, 0, 0)
        layout.addWidget(self.white_name_label, 0, 1)
        layout.addWidget(self.white_name_edit, 0, 2, 1, 2)

        layout.addWidget(self.white_engine_radio, 1, 0)
        layout.addWidget(self.white_engine_combo, 1, 1, 1, 2)
        layout.addWidget(self.white_engine_button, 1, 3)

        return group

    def _create_search_group(self) -> QGroupBox:
        self.search_group = QGroupBox("AI探索条件")
        layout = QGridLayout(self.search_group)
        self.search_common_check = QCheckBox("先手後手共通")
        self.search_common_check.setChecked(True)
        layout.addWidget(self.search_common_check, 0, 0, 1, 5)

        column_labels = ("対象", "探索方式", "深さ", "ノード数", "思考時間（ms）")
        for column, label in enumerate(column_labels):
            layout.addWidget(QLabel(label), 1, column)

        self._search_rows: dict[str, tuple[QLabel, QComboBox, dict[SearchMode, QLineEdit]]] = {}
        for row, (key, label_text) in enumerate((("common", "共通"), ("black", "先手"), ("white", "後手")), start=2):
            label = QLabel(label_text)
            mode_combo = QComboBox()
            for mode, mode_label in SEARCH_MODE_LABELS.items():
                mode_combo.addItem(mode_label, mode)
            inputs = {}
            layout.addWidget(label, row, 0)
            layout.addWidget(mode_combo, row, 1)
            for column, (mode, (default, _, _)) in enumerate(SEARCH_VALUE_LIMITS.items(), start=2):
                field = QLineEdit(str(default))
                field.setAlignment(Qt.AlignmentFlag.AlignRight)
                field.setAccessibleName(f"{label_text} {column_labels[column]}")
                layout.addWidget(field, row, column)
                inputs[mode] = field
            self._search_rows[key] = (label, mode_combo, inputs)

        self.search_monitor_label = QLabel("通信監視上限（分・安全対策）")
        self.search_monitor_edit = QLineEdit(str(DEFAULT_SEARCH_RESPONSE_LIMIT_MINUTES))
        self.search_monitor_edit.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.search_monitor_label.setBuddy(self.search_monitor_edit)
        self.search_monitor_edit.setToolTip("固定深さ・固定ノード数の応答を待つ上限です。指定する深さやノード数は変わりません。")
        layout.addWidget(self.search_monitor_label, 5, 0, 1, 3)
        layout.addWidget(self.search_monitor_edit, 5, 3)

        self.search_error_label = QLabel()
        self.search_error_label.setWordWrap(True)
        layout.addWidget(self.search_error_label, 6, 0, 1, 5)
        return self.search_group

    def _create_start_position_group(self) -> QGroupBox:
        group = QGroupBox("開始局面")
        layout = QGridLayout()
        group.setLayout(layout)

        self.start_initial_radio = QRadioButton("初期局面")
        self.start_initial_radio.setChecked(True)

        self.initial_position_combo = QComboBox()
        self.initial_position_combo.addItem("平手")

        self.start_current_radio = QRadioButton("現在の局面")
        self.start_file_radio = QRadioButton("局面集から選ぶ")

        self.position_file_label = QLabel("使用ファイル")
        self.position_file_edit = QLineEdit()
        self.position_file_button = QPushButton("ファイル選択...")

        self.order_group = QGroupBox("順番")
        order_layout = QVBoxLayout()
        self.order_group.setLayout(order_layout)

        self.order_first_radio = QRadioButton("最初から")
        self.order_random_radio = QRadioButton("ランダム")
        self.order_random_radio.setChecked(True)

        order_layout.addWidget(self.order_first_radio)
        order_layout.addWidget(self.order_random_radio)

        self.swap_side_each_position_check = QCheckBox("各局面で手番を入れ替え")

        layout.addWidget(self.start_initial_radio, 0, 0)
        layout.addWidget(self.initial_position_combo, 0, 1)

        layout.addWidget(self.start_current_radio, 1, 0, 1, 2)
        layout.addWidget(self.start_file_radio, 2, 0, 1, 2)

        layout.addWidget(self.position_file_label, 3, 0)
        layout.addWidget(self.position_file_edit, 3, 1)
        layout.addWidget(self.position_file_button, 4, 1)

        layout.addWidget(self.order_group, 5, 0, 1, 2)
        layout.addWidget(self.swap_side_each_position_check, 6, 0, 1, 2)

        return group

    # =========================
    # 右側
    # =========================

    def _create_time_group(self) -> QGroupBox:
        group = QGroupBox("時間設定")
        layout = QGridLayout()
        group.setLayout(layout)

        def make_hour_spin(value: int = 0) -> QSpinBox:
            spin = QSpinBox()
            spin.setRange(0, 99)
            spin.setValue(value)
            return spin

        def make_min_spin(value: int = 10) -> QSpinBox:
            spin = QSpinBox()
            spin.setRange(0, 59)
            spin.setValue(value)
            return spin

        def make_sec_spin(
            value: int = 1,
            minimum: int = 0,
            maximum: int = 999,
        ) -> QSpinBox:
            spin = QSpinBox()
            spin.setRange(minimum, maximum)
            spin.setValue(value)
            return spin

        def make_ms_spin(value: int = 0) -> QSpinBox:
            spin = QSpinBox()
            spin.setRange(0, 999)
            spin.setSingleStep(100)
            spin.setValue(value)
            return spin

        # =========================
        # 持ち時間
        # =========================
        self.time_main_radio = QRadioButton("持ち時間")
        self.time_main_radio.setChecked(True)

        self.time_common_check = QCheckBox("先手後手共通")
        self.time_common_check.setChecked(True)

        self.main_hour_spin = make_hour_spin(0)
        self.main_min_spin = make_min_spin(10)

        self.black_main_hour_spin = make_hour_spin(0)
        self.black_main_min_spin = make_min_spin(10)
        self.white_main_hour_spin = make_hour_spin(0)
        self.white_main_min_spin = make_min_spin(10)

        # =========================
        # 秒読み
        # =========================
        self.byoyomi_radio = QRadioButton("秒読み")

        self.byoyomi_common_check = QCheckBox("先手後手共通")
        self.byoyomi_common_check.setChecked(True)

        self.byoyomi_min_spin = make_min_spin(0)
        self.byoyomi_sec_spin = make_sec_spin(5, 0, 59)
        self.byoyomi_ms_spin = make_ms_spin(0)

        self.black_byoyomi_min_spin = make_min_spin(0)
        self.black_byoyomi_sec_spin = make_sec_spin(5, 0, 59)
        self.black_byoyomi_ms_spin = make_ms_spin(0)

        self.white_byoyomi_min_spin = make_min_spin(0)
        self.white_byoyomi_sec_spin = make_sec_spin(5, 0, 59)
        self.white_byoyomi_ms_spin = make_ms_spin(0)

        # =========================
        # 1手ごとの加算
        # =========================
        self.increment_radio = QRadioButton("1手ごとの加算")

        self.increment_common_check = QCheckBox("先手後手共通")
        self.increment_common_check.setChecked(True)

        self.increment_min_spin = make_min_spin(0)
        self.increment_sec_spin = make_sec_spin(1, 0, 59)
        self.increment_ms_spin = make_ms_spin(0)

        self.black_increment_min_spin = make_min_spin(0)
        self.black_increment_sec_spin = make_sec_spin(1, 0, 59)
        self.black_increment_ms_spin = make_ms_spin(0)

        self.white_increment_min_spin = make_min_spin(0)
        self.white_increment_sec_spin = make_sec_spin(1, 0, 59)
        self.white_increment_ms_spin = make_ms_spin(0)

        # =========================
        # なし
        # =========================
        self.no_time_radio = QRadioButton("秒読みも加算もなし")

        self.time_button_group = QButtonGroup(self)
        self.time_button_group.addButton(self.time_main_radio)
        self.time_button_group.addButton(self.byoyomi_radio)
        self.time_button_group.addButton(self.increment_radio)
        self.time_button_group.addButton(self.no_time_radio)

        row = 0

        # 持ち時間
        layout.addWidget(self.time_main_radio, row, 0)
        layout.addWidget(self.time_common_check, row, 1, 1, 4)
        row += 1

        layout.addWidget(QLabel("共通"), row, 1)
        layout.addWidget(self.main_hour_spin, row, 2)
        layout.addWidget(QLabel("時間"), row, 3)
        layout.addWidget(self.main_min_spin, row, 4)
        layout.addWidget(QLabel("分"), row, 5)
        row += 1

        layout.addWidget(QLabel("先手"), row, 1)
        layout.addWidget(self.black_main_hour_spin, row, 2)
        layout.addWidget(QLabel("時間"), row, 3)
        layout.addWidget(self.black_main_min_spin, row, 4)
        layout.addWidget(QLabel("分"), row, 5)
        row += 1

        layout.addWidget(QLabel("後手"), row, 1)
        layout.addWidget(self.white_main_hour_spin, row, 2)
        layout.addWidget(QLabel("時間"), row, 3)
        layout.addWidget(self.white_main_min_spin, row, 4)
        layout.addWidget(QLabel("分"), row, 5)
        row += 1

        # 秒読み
        layout.addWidget(self.byoyomi_radio, row, 0)
        layout.addWidget(self.byoyomi_common_check, row, 1, 1, 4)
        row += 1

        layout.addWidget(QLabel("共通"), row, 1)
        layout.addWidget(self.byoyomi_min_spin, row, 2)
        layout.addWidget(QLabel("分"), row, 3)
        layout.addWidget(self.byoyomi_sec_spin, row, 4)
        layout.addWidget(QLabel("秒"), row, 5)
        layout.addWidget(self.byoyomi_ms_spin, row, 6)
        layout.addWidget(QLabel("ms"), row, 7)
        row += 1

        layout.addWidget(QLabel("先手"), row, 1)
        layout.addWidget(self.black_byoyomi_min_spin, row, 2)
        layout.addWidget(QLabel("分"), row, 3)
        layout.addWidget(self.black_byoyomi_sec_spin, row, 4)
        layout.addWidget(QLabel("秒"), row, 5)
        layout.addWidget(self.black_byoyomi_ms_spin, row, 6)
        layout.addWidget(QLabel("ms"), row, 7)
        row += 1

        layout.addWidget(QLabel("後手"), row, 1)
        layout.addWidget(self.white_byoyomi_min_spin, row, 2)
        layout.addWidget(QLabel("分"), row, 3)
        layout.addWidget(self.white_byoyomi_sec_spin, row, 4)
        layout.addWidget(QLabel("秒"), row, 5)
        layout.addWidget(self.white_byoyomi_ms_spin, row, 6)
        layout.addWidget(QLabel("ms"), row, 7)
        row += 1

        # 1手ごとの加算
        layout.addWidget(self.increment_radio, row, 0)
        layout.addWidget(self.increment_common_check, row, 1, 1, 4)
        row += 1

        layout.addWidget(QLabel("共通"), row, 1)
        layout.addWidget(self.increment_min_spin, row, 2)
        layout.addWidget(QLabel("分"), row, 3)
        layout.addWidget(self.increment_sec_spin, row, 4)
        layout.addWidget(QLabel("秒"), row, 5)
        layout.addWidget(self.increment_ms_spin, row, 6)
        layout.addWidget(QLabel("ms"), row, 7)
        row += 1

        layout.addWidget(QLabel("先手"), row, 1)
        layout.addWidget(self.black_increment_min_spin, row, 2)
        layout.addWidget(QLabel("分"), row, 3)
        layout.addWidget(self.black_increment_sec_spin, row, 4)
        layout.addWidget(QLabel("秒"), row, 5)
        layout.addWidget(self.black_increment_ms_spin, row, 6)
        layout.addWidget(QLabel("ms"), row, 7)
        row += 1

        layout.addWidget(QLabel("後手"), row, 1)
        layout.addWidget(self.white_increment_min_spin, row, 2)
        layout.addWidget(QLabel("分"), row, 3)
        layout.addWidget(self.white_increment_sec_spin, row, 4)
        layout.addWidget(QLabel("秒"), row, 5)
        layout.addWidget(self.white_increment_ms_spin, row, 6)
        layout.addWidget(QLabel("ms"), row, 7)
        row += 1

        # なし
        layout.addWidget(self.no_time_radio, row, 0, 1, 4)

        return group

    def _create_end_group(self) -> QGroupBox:
        group = QGroupBox("終局条件")
        layout = QGridLayout(group)
        self.repetition_adjudication_combo = QComboBox()
        self.mutual_entry_adjudication_combo = QComboBox()
        for combo in (self.repetition_adjudication_combo, self.mutual_entry_adjudication_combo):
            for method in Adjudication:
                combo.addItem(method.value, method)
            combo.currentIndexChanged.connect(self._refresh_end_state)
        self.mutual_entry_check = QCheckBox("相入玉による自動終局")
        self.mutual_entry_plies_edit = QLineEdit("20")
        self.impasse_scoring_check = QCheckBox("持将棋の点数判定")
        self.impasse_threshold_edit = QLineEdit("14")
        self.restart_mode_combo = QComboBox()
        self.restart_mode_combo.addItem("確認", False)
        self.restart_mode_combo.addItem("自動", True)
        self.restart_limit_edit = QLineEdit("3")
        self.end_error_label = QLabel()
        self.end_error_label.setWordWrap(True)
        layout.addWidget(QLabel("千日手（同一局面4回）"), 0, 0)
        layout.addWidget(self.repetition_adjudication_combo, 0, 1)
        layout.addWidget(self.mutual_entry_check, 1, 0, 1, 2)
        layout.addWidget(QLabel("相入玉の継続手数"), 2, 0)
        layout.addWidget(self.mutual_entry_plies_edit, 2, 1)
        layout.addWidget(QLabel("相入玉の裁定"), 3, 0)
        layout.addWidget(self.mutual_entry_adjudication_combo, 3, 1)
        layout.addWidget(self.impasse_scoring_check, 4, 0, 1, 2)
        layout.addWidget(QLabel("持将棋の基準点"), 5, 0)
        layout.addWidget(self.impasse_threshold_edit, 5, 1)
        layout.addWidget(QLabel("指し直しの開始"), 6, 0)
        layout.addWidget(self.restart_mode_combo, 6, 1)
        layout.addWidget(QLabel("自動指し直しの上限"), 7, 0)
        layout.addWidget(self.restart_limit_edit, 7, 1)
        layout.addWidget(self.end_error_label, 8, 0, 1, 2)
        self.mutual_entry_check.toggled.connect(self._refresh_end_state)
        self.impasse_scoring_check.toggled.connect(self._refresh_end_state)
        self.restart_mode_combo.currentIndexChanged.connect(self._refresh_end_state)
        self._refresh_end_state()
        return group

    def _refresh_end_state(self) -> None:
        mutual = self.mutual_entry_check.isChecked()
        scoring = self.impasse_scoring_check.isChecked()
        self.mutual_entry_plies_edit.setEnabled(mutual)
        self.mutual_entry_adjudication_combo.setEnabled(mutual)
        self.impasse_threshold_edit.setEnabled(scoring)
        for combo in (self.repetition_adjudication_combo, self.mutual_entry_adjudication_combo):
            row = combo.findData(Adjudication.IMPASSE)
            combo.model().item(row).setEnabled(scoring)
        restart = self.repetition_adjudication_combo.currentData().restarts or (
            mutual and self.mutual_entry_adjudication_combo.currentData().restarts
        )
        self.restart_mode_combo.setEnabled(restart)
        self.restart_limit_edit.setEnabled(restart and bool(self.restart_mode_combo.currentData()))
        self.end_error_label.clear()

    def _get_end_settings(self) -> dict[str, object]:
        settings = {
            "mutual_entry_enabled": self.mutual_entry_check.isChecked(),
            "impasse_scoring_enabled": self.impasse_scoring_check.isChecked(),
            "repetition_adjudication": self.repetition_adjudication_combo.currentData(),
            "mutual_entry_adjudication": self.mutual_entry_adjudication_combo.currentData(),
        }
        if self.restart_mode_combo.isEnabled():
            settings["automatic_restart"] = self.restart_mode_combo.currentData()
        for key, field, label, maximum in (
            ("mutual_entry_plies", self.mutual_entry_plies_edit, "相入玉の継続手数", 10000),
            ("impasse_threshold", self.impasse_threshold_edit, "持将棋の基準点", 15),
            ("restart_limit", self.restart_limit_edit, "自動指し直しの上限", 100),
        ):
            if field.isEnabled():
                settings[key] = self._read_search_integer(field, label, 1, maximum)
        EndSettings.from_mapping(settings)
        return settings

    def _create_match_option_group(self) -> QGroupBox:
        group = QGroupBox("対局オプション")
        layout = QGridLayout()
        group.setLayout(layout)

        self.max_moves_check = QCheckBox("手数が")
        self.max_moves_spin = QSpinBox()
        self.max_moves_spin.setRange(1, 10000)
        self.max_moves_spin.setValue(1000)
        self.max_moves_label = QLabel("手に達したら引き分けにする")

        self.lose_on_time_check = QCheckBox("時間切れを負けにする")

        self.ai_move_min_label = QLabel("AIの最短着手時間")
        self.ai_move_min_combo = QComboBox()
        for minimum in AI_MOVE_MIN_MS_VALUES:
            label = "待機なし" if minimum == 0 else f"{minimum / 1000:g}秒"
            self.ai_move_min_combo.addItem(label, minimum)
        self.load_ai_move_min_ms(DEFAULT_AI_MOVE_MIN_MS)
        self.ai_move_min_label.setBuddy(self.ai_move_min_combo)
        tooltip = (
            "AIの手番開始から着手が表示されるまでの最短時間です。\n"
            "探索が早く終わった場合だけ待機します。探索条件は変わらず、待機分は対局時計を消費しません。\n"
            "研究や高速対局では「待機なし」を選べます。"
        )
        self.ai_move_min_label.setToolTip(tooltip)
        self.ai_move_min_combo.setToolTip(tooltip)
        self.show_game_result_check = QCheckBox("終局時に結果を表示")
        self.show_game_result_check.setChecked(True)

        layout.addWidget(self.max_moves_check, 0, 0)
        layout.addWidget(self.max_moves_spin, 0, 1)
        layout.addWidget(self.max_moves_label, 0, 2)

        layout.addWidget(self.lose_on_time_check, 1, 0, 1, 3)
        layout.addWidget(self.ai_move_min_label, 2, 0, 1, 2)
        layout.addWidget(self.ai_move_min_combo, 2, 2)
        layout.addWidget(self.show_game_result_check, 3, 0, 1, 3)

        return group

    def _create_continuous_group(self) -> QGroupBox:
        group = QGroupBox("連続対局")
        layout = QGridLayout()
        group.setLayout(layout)

        self.continuous_check = QCheckBox("連続対局")
        self.continuous_games_label = QLabel("連続対局数")
        self.continuous_games_spin = QSpinBox()
        self.continuous_games_spin.setRange(1, 10000)
        self.continuous_games_spin.setValue(2)

        self.swap_side_each_game_check = QCheckBox("対局ごとに手番を入れ替え")
        self.swap_side_each_game_check.setChecked(True)

        layout.addWidget(self.continuous_check, 0, 0, 1, 3)
        layout.addWidget(self.continuous_games_label, 1, 0)
        layout.addWidget(self.continuous_games_spin, 1, 1)
        layout.addWidget(self.swap_side_each_game_check, 2, 0, 1, 3)

        return group

    def _create_kifu_save_group(self) -> QGroupBox:
        group = QGroupBox("棋譜自動保存")
        layout = QGridLayout()
        group.setLayout(layout)

        self.auto_save_check = QCheckBox("棋譜自動保存")
        self.save_dir_label = QLabel("保存場所")
        self.save_dir_edit = QLineEdit()
        self.save_dir_button = QPushButton("保存場所指定...")

        self.kifu_format_label = QLabel("棋譜形式")
        self.kifu_format_combo = QComboBox()
        self.kifu_format_combo.addItem("追加情報付きKI2", Ki2OutputFormat.ENRICHED.value)
        self.kifu_format_combo.addItem("基本KI2", Ki2OutputFormat.BASIC.value)
        self.save_interrupted_check = QCheckBox("中断した対局も保存")
        self.autosave_hint = QLabel()
        self.autosave_hint.setWordWrap(True)

        layout.addWidget(self.auto_save_check, 0, 0, 1, 3)
        layout.addWidget(self.save_dir_label, 1, 0)
        layout.addWidget(self.save_dir_edit, 1, 1)
        layout.addWidget(self.save_dir_button, 2, 2)

        layout.addWidget(self.kifu_format_label, 3, 0)
        layout.addWidget(self.kifu_format_combo, 3, 1)
        layout.addWidget(self.save_interrupted_check, 4, 0, 1, 3)
        layout.addWidget(self.autosave_hint, 5, 0, 1, 3)

        return group

    # =========================
    # signals
    # =========================

    def _connect_signals(self) -> None:
        for widget in [
            self.black_human_radio,
            self.black_engine_radio,
            self.white_human_radio,
            self.white_engine_radio,
            self.start_initial_radio,
            self.start_current_radio,
            self.start_file_radio,
            self.time_main_radio,
            self.byoyomi_radio,
            self.increment_radio,
            self.no_time_radio,
            self.max_moves_check,
            self.continuous_check,
            self.auto_save_check,
        ]:
            widget.toggled.connect(self._refresh_enabled_state)

        self.black_engine_button.clicked.connect(
            lambda: self._select_engine_file(self.black_engine_combo)
        )
        self.white_engine_button.clicked.connect(
            lambda: self._select_engine_file(self.white_engine_combo)
        )

        self.position_file_button.clicked.connect(self._select_position_file)
        self.save_dir_button.clicked.connect(self._select_save_dir)
        self.kifu_format_combo.currentIndexChanged.connect(self._refresh_enabled_state)
        self.time_common_check.toggled.connect(self._refresh_enabled_state)
        self.byoyomi_common_check.toggled.connect(self._refresh_enabled_state)
        self.increment_common_check.toggled.connect(self._refresh_enabled_state)
        self.search_common_check.toggled.connect(self._refresh_search_state)
        self.search_monitor_edit.textChanged.connect(self.search_error_label.clear)
        for _, mode_combo, inputs in self._search_rows.values():
            mode_combo.currentIndexChanged.connect(self._refresh_search_state)
            for field in inputs.values():
                field.textChanged.connect(self.search_error_label.clear)

    def _refresh_enabled_state(self) -> None:
        self._refresh_search_state()
        has_ai = self.black_engine_radio.isChecked() or self.white_engine_radio.isChecked()
        self.ai_move_min_combo.setEnabled(has_ai)
        self.ai_move_min_label.setEnabled(has_ai)
        autosave = self.auto_save_check.isChecked()
        for widget in (self.save_dir_edit, self.save_dir_button, self.kifu_format_combo, self.save_interrupted_check):
            widget.setEnabled(autosave)
        basic = self.kifu_format_combo.currentData() == Ki2OutputFormat.BASIC.value
        self.autosave_hint.setVisible(autosave)
        self.autosave_hint.setText("配置完了局のみ保存し、配置手順や時計などの追加情報を省略します。" if basic else
                                   "配置途中の終局は配置棋譜（.rrkifu）で保存します。")
        byoyomi = self.byoyomi_radio.isChecked()
        increment = self.increment_radio.isChecked()
        main_time = self.time_main_radio.isChecked() or increment

        # =========================
        # 持ち時間
        # =========================
        self.time_common_check.setEnabled(main_time)

        main_common = main_time and self.time_common_check.isChecked()
        main_individual = main_time and not self.time_common_check.isChecked()

        self.main_hour_spin.setEnabled(main_common)
        self.main_min_spin.setEnabled(main_common)

        self.black_main_hour_spin.setEnabled(main_individual)
        self.black_main_min_spin.setEnabled(main_individual)
        self.white_main_hour_spin.setEnabled(main_individual)
        self.white_main_min_spin.setEnabled(main_individual)

        # =========================
        # 秒読み
        # =========================
        self.byoyomi_common_check.setEnabled(byoyomi)

        byoyomi_common = byoyomi and self.byoyomi_common_check.isChecked()
        byoyomi_individual = byoyomi and not self.byoyomi_common_check.isChecked()

        self.byoyomi_min_spin.setEnabled(byoyomi_common)
        self.byoyomi_sec_spin.setEnabled(byoyomi_common)
        self.byoyomi_ms_spin.setEnabled(byoyomi_common)

        self.black_byoyomi_min_spin.setEnabled(byoyomi_individual)
        self.black_byoyomi_sec_spin.setEnabled(byoyomi_individual)
        self.black_byoyomi_ms_spin.setEnabled(byoyomi_individual)

        self.white_byoyomi_min_spin.setEnabled(byoyomi_individual)
        self.white_byoyomi_sec_spin.setEnabled(byoyomi_individual)
        self.white_byoyomi_ms_spin.setEnabled(byoyomi_individual)

        # =========================
        # 1手ごとの加算
        # =========================
        self.increment_common_check.setEnabled(increment)

        increment_common = increment and self.increment_common_check.isChecked()
        increment_individual = increment and not self.increment_common_check.isChecked()

        self.increment_min_spin.setEnabled(increment_common)
        self.increment_sec_spin.setEnabled(increment_common)
        self.increment_ms_spin.setEnabled(increment_common)

        self.black_increment_min_spin.setEnabled(increment_individual)
        self.black_increment_sec_spin.setEnabled(increment_individual)
        self.black_increment_ms_spin.setEnabled(increment_individual)

        self.white_increment_min_spin.setEnabled(increment_individual)
        self.white_increment_sec_spin.setEnabled(increment_individual)
        self.white_increment_ms_spin.setEnabled(increment_individual)

    def _active_search_rows(self) -> dict[str, str]:
        sides = [
            side for side, button in (("black", self.black_engine_radio), ("white", self.white_engine_radio))
            if button.isChecked()
        ]
        if len(sides) == 2 and self.search_common_check.isChecked():
            return dict.fromkeys(sides, "common")
        return {side: side for side in sides}

    def _refresh_search_state(self) -> None:
        active_rows = self._active_search_rows()
        common = "common" in active_rows.values()
        self.search_group.setEnabled(bool(active_rows))
        self.search_common_check.setEnabled(len(active_rows) == 2)
        uses_monitor = False
        for key, (label, mode_combo, inputs) in self._search_rows.items():
            visible = (key == "common") == common
            active = key in active_rows.values()
            label.setVisible(visible)
            mode_combo.setVisible(visible)
            mode_combo.setEnabled(active)
            selected = mode_combo.currentData()
            for mode, field in inputs.items():
                field.setVisible(visible)
                field.setEnabled(active and selected == mode)
            uses_monitor = uses_monitor or (active and selected in FIXED_WORK_MODES)
        self.search_monitor_label.setEnabled(uses_monitor)
        self.search_monitor_edit.setEnabled(uses_monitor)
        self.search_error_label.clear()

    @staticmethod
    def _read_search_integer(field: QLineEdit, label: str, minimum: int, maximum: int) -> int:
        text = field.text().strip()
        try:
            value = int(text) if text.isdecimal() else 0
        except ValueError:
            value = 0
        if not minimum <= value <= maximum:
            raise ValueError(f"{label}は {minimum}〜{maximum} の整数で入力してください。")
        return value

    def _get_search_settings(self, time_mode: str) -> dict[str, SearchSettings]:
        active_rows = self._active_search_rows()
        modes = {key: self._search_rows[key][1].currentData() for key in active_rows.values()}
        response_limit_ms = None
        if any(mode in FIXED_WORK_MODES for mode in modes.values()):
            minutes = self._read_search_integer(
                self.search_monitor_edit, "通信監視上限（分）",
                MIN_SEARCH_RESPONSE_LIMIT_MINUTES, MAX_SEARCH_RESPONSE_LIMIT_MINUTES,
            )
            response_limit_ms = minutes * MS_PER_MINUTE

        settings_by_row = {}
        for key, mode in modes.items():
            label, _, inputs = self._search_rows[key]
            value = None
            if mode in SEARCH_VALUE_LIMITS:
                _, minimum, maximum = SEARCH_VALUE_LIMITS[mode]
                unit = "（ms）" if mode == SearchMode.MOVETIME else ""
                value = self._read_search_integer(
                    inputs[mode], f"{label.text()}の{SEARCH_MODE_LABELS[mode]}{unit}", minimum, maximum,
                )
            try:
                settings_by_row[key] = validate_search_settings(
                    SearchSettings(mode, value, response_limit_ms if mode in FIXED_WORK_MODES else None),
                    time_mode,
                )
            except ValueError as exc:
                raise ValueError(f"{label.text()}の探索設定。{exc}") from exc

        return {f"{side}_search_settings": settings_by_row[key] for side, key in active_rows.items()}

    def _create_experimental_group(self) -> QGroupBox:
        group = QGroupBox("試験的WDL")
        layout = QVBoxLayout(group)
        self.experimental_wdl_check = QCheckBox("条件を確認し、この対局だけ試験的WDLを要求する")
        self.experimental_manifest_button = QPushButton("試験用マニフェストを選ぶ…")
        self.experimental_preset_check = QCheckBox("この対局に配布プリセット C0001 を使う")
        self.experimental_wdl_note = QLabel()
        self.experimental_wdl_note.setTextFormat(Qt.TextFormat.PlainText)
        self.experimental_wdl_note.setWordWrap(True)
        for widget in (self.experimental_manifest_button, self.experimental_preset_check,
                       self.experimental_wdl_check, self.experimental_wdl_note):
            layout.addWidget(widget)
        self.experimental_manifest_button.clicked.connect(self._choose_experimental_manifest)
        self.reset_experimental_wdl()
        return group

    def reset_experimental_wdl(self) -> None:
        self._experimental_manifest = None
        self.experimental_wdl_check.setChecked(False)
        self.experimental_preset_check.setChecked(False)
        self.experimental_preset_check.hide()
        self.experimental_wdl_note.setText(EXPERIMENTAL_CONDITIONS)

    def _choose_experimental_manifest(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "試験用マニフェスト", "", "JSON (*.json)")
        if path:
            self.set_experimental_manifest(Path(path))

    def set_experimental_manifest(self, path: Path) -> None:
        self.reset_experimental_wdl()
        try:
            self._experimental_manifest = load_experimental_manifest(path)
        except (ValueError, OSError, RecursionError) as exc:
            self.experimental_wdl_note.setText(f"試験用マニフェストを確認できません。{exc}")
        else:
            reference = self._experimental_manifest.reference is not None
            self.experimental_preset_check.setVisible(reference)
            conditions = REFERENCE_CONDITIONS if reference else EXPERIMENTAL_CONDITIONS
            self.experimental_wdl_note.setText(f"{conditions}\n{self._experimental_manifest.source.accuracy}")

    @property
    def experimental_manifest(self) -> ExperimentalWDLManifest | None:
        manifest = self._experimental_manifest
        if manifest is not None and manifest.reference is not None:
            return manifest if self.experimental_preset_check.isChecked() else None
        return manifest if self.experimental_wdl_check.isChecked() else None

    def accept(self) -> None:
        if self._directory_check is not None and not self._directory_check.done():
            return
        try:
            self._get_end_settings()
        except ValueError as exc:
            self.end_error_label.setText(str(exc))
            self._settings_scroll_area.ensureWidgetVisible(self.end_error_label)
            return
        try:
            self._get_search_settings(self._time_mode())
        except ValueError as exc:
            self.search_error_label.setText(str(exc))
            self._settings_scroll_area.ensureWidgetVisible(self.search_error_label)
            return
        if self.experimental_wdl_check.isChecked() or self.experimental_preset_check.isChecked():
            manifest = self.experimental_manifest
            settings = self.get_settings()
            reason = (manifest.match_problem(settings, EndSettings.from_mapping(settings))
                      if manifest is not None else "試験用マニフェストを選び、配布プリセットを指定してください。")
            if reason:
                self.experimental_wdl_note.setText(reason + "　通常対局は試験のチェックを外して開始できます。")
                self._settings_scroll_area.ensureWidgetVisible(self.experimental_wdl_note)
                return
        mode = Ki2OutputFormat(self.kifu_format_combo.currentData())
        raw = self.save_dir_edit.text().strip()
        choice = AutosaveSettings(
            self.auto_save_check.isChecked(), Path(raw) if raw else None, mode,
            self.save_interrupted_check.isChecked(), self._autosave_defaults.basic_approval_version,
        )
        if not choice.enabled:
            self._accept_autosave(choice)
        elif choice.directory is None or not choice.directory.is_absolute() or "\0" in raw:
            self._invalid_autosave(choice, "自動保存先には既存または作成可能な絶対パスを指定してください。")
        else:
            self._check_directory(choice)

    def load_autosave_settings(self, choice: AutosaveSettings) -> None:
        self._autosave_defaults = choice
        self._match_autosave = choice
        self.autosave_to_remember = None
        self.auto_save_check.setChecked(choice.enabled)
        self.save_dir_edit.setText(str(choice.directory) if choice.directory else "")
        self.kifu_format_combo.setCurrentIndex(self.kifu_format_combo.findData(choice.format.value))
        self.save_interrupted_check.setChecked(choice.interrupted)

    def load_ai_move_min_ms(self, minimum: int) -> None:
        self.ai_move_min_combo.setCurrentIndex(self.ai_move_min_combo.findData(minimum))

    def reject(self) -> None:
        self._directory_choice = None
        super().reject()

    def _check_directory(self, choice: AutosaveSettings, *, create: bool = False) -> None:
        future = Future()
        directory = choice.directory

        def check() -> None:
            try:
                if create:
                    directory.mkdir(parents=True, exist_ok=True)
                if not S_ISDIR(directory.stat().st_mode):
                    raise NotADirectoryError(str(directory))
            except (OSError, ValueError) as exc:
                future.set_result((exc, create))
            else:
                future.set_result((None, create))

        self._directory_choice = choice
        self._directory_check = future
        self._settings_scroll_area.setEnabled(False)
        self._start_button.setEnabled(False)
        Thread(target=check, name="autosave-directory", daemon=True).start()
        self._directory_timer.start()

    def _directory_checked(self) -> None:
        future = self._directory_check
        if future is None or not future.done():
            return
        self._directory_timer.stop()
        self._directory_check = None
        choice, self._directory_choice = self._directory_choice, None
        self._settings_scroll_area.setEnabled(True)
        self._start_button.setEnabled(True)
        if choice is None:
            return
        error, created = future.result()
        if error is None:
            self._accept_autosave(choice)
        elif isinstance(error, FileNotFoundError) and not created and KifuDialogs(self).confirm(
            "自動保存先の作成", f"次のディレクトリを作成しますか？\n{choice.directory}", "作成する",
        ):
            self._check_directory(choice, create=True)
        else:
            self._invalid_autosave(choice, f"自動保存先を使用できません。\n{error}")

    def _invalid_autosave(self, choice: AutosaveSettings, reason: str) -> None:
        if KifuDialogs(self).confirm("自動保存先を確認", reason, "今回だけ自動保存なしで開始"):
            self._match_autosave = replace(choice, enabled=False)
            self.autosave_to_remember = None
            super().accept()
        else:
            self._settings_scroll_area.ensureWidgetVisible(self.save_dir_edit)
            self.save_dir_edit.setFocus()

    def _accept_autosave(self, choice: AutosaveSettings) -> None:
        if (choice.enabled and choice.format is Ki2OutputFormat.BASIC
                and choice.basic_approval_version != BASIC_APPROVAL_VERSION):
            if not KifuDialogs(self).confirm(
                "基本KI2の情報省略",
                "自動保存時に対局者の種類、エンジン情報、探索条件、時計設定・残高、終局条件、"
                "対局状態の注釈、終局理由、裁定、持将棋の採点と、配置手順を省略します。\n"
                "対局者名、開始局面、着手、勝敗は基本KI2に記録します。",
                "省略を承認",
            ):
                return
            choice = replace(choice, basic_approval_version=BASIC_APPROVAL_VERSION)
        self._match_autosave = choice
        self.autosave_to_remember = choice
        super().accept()

    def _select_engine_file(self, combo: QComboBox) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "エンジンを選択",
            "",
            "Executable Files (*.exe);;All Files (*)",
        )

        if not path:
            return

        if combo.findText(path) == -1:
            combo.addItem(path)

        combo.setCurrentText(path)

    def _select_position_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "局面集を選択",
            "",
            "Position Files (*.txt *.sfen *.kif);;All Files (*)",
        )

        if path:
            self.position_file_edit.setText(path)

    def _select_save_dir(self) -> None:
        current = self.save_dir_edit.text().strip()
        path = KifuDialogs(self).choose_directory("棋譜保存場所を選択", Path(current) if current else None)

        if path:
            self.save_dir_edit.setText(str(path))

    # =========================
    # settings
    # =========================

    def _time_to_ms(
        self,
        minute_spin: QSpinBox,
        sec_spin: QSpinBox,
        ms_spin: QSpinBox,
    ) -> int:
        return (
            minute_spin.value() * 60 * 1000
            + sec_spin.value() * 1000
            + ms_spin.value()
        )

    def get_settings(self) -> dict[str, object]:
        time_mode = self._time_mode()

        # =========================
        # 持ち時間
        # =========================
        main_time_common = self.time_common_check.isChecked()

        if main_time_common:
            black_main_hour = self.main_hour_spin.value()
            black_main_min = self.main_min_spin.value()
            white_main_hour = self.main_hour_spin.value()
            white_main_min = self.main_min_spin.value()
        else:
            black_main_hour = self.black_main_hour_spin.value()
            black_main_min = self.black_main_min_spin.value()
            white_main_hour = self.white_main_hour_spin.value()
            white_main_min = self.white_main_min_spin.value()

        # =========================
        # 秒読み
        # =========================
        byoyomi_common = self.byoyomi_common_check.isChecked()

        if byoyomi_common:
            black_byoyomi_ms = self._time_to_ms(
                self.byoyomi_min_spin,
                self.byoyomi_sec_spin,
                self.byoyomi_ms_spin,
            )
            white_byoyomi_ms = black_byoyomi_ms
        else:
            black_byoyomi_ms = self._time_to_ms(
                self.black_byoyomi_min_spin,
                self.black_byoyomi_sec_spin,
                self.black_byoyomi_ms_spin,
            )
            white_byoyomi_ms = self._time_to_ms(
                self.white_byoyomi_min_spin,
                self.white_byoyomi_sec_spin,
                self.white_byoyomi_ms_spin,
            )

        # =========================
        # 1手ごとの加算
        # =========================
        increment_common = self.increment_common_check.isChecked()

        if increment_common:
            black_increment_ms = self._time_to_ms(
                self.increment_min_spin,
                self.increment_sec_spin,
                self.increment_ms_spin,
            )
            white_increment_ms = black_increment_ms
        else:
            black_increment_ms = self._time_to_ms(
                self.black_increment_min_spin,
                self.black_increment_sec_spin,
                self.black_increment_ms_spin,
            )
            white_increment_ms = self._time_to_ms(
                self.white_increment_min_spin,
                self.white_increment_sec_spin,
                self.white_increment_ms_spin,
            )

        return {
            **self._get_search_settings(time_mode),
            **self._get_end_settings(),
            "ai_move_min_ms": self.ai_move_min_combo.currentData(),
            "show_game_result": self.show_game_result_check.isChecked(),
            "black_player": "AI" if self.black_engine_radio.isChecked() else "Human",
            "black_name": self.black_name_edit.text().strip(),
            "black_engine_path": self.black_engine_combo.currentText().strip(),

            "white_player": "AI" if self.white_engine_radio.isChecked() else "Human",
            "white_name": self.white_name_edit.text().strip(),
            "white_engine_path": self.white_engine_combo.currentText().strip(),

            "start_position_mode": self._start_position_mode(),
            "initial_position_type": self.initial_position_combo.currentText(),
            "position_file_path": self.position_file_edit.text().strip(),
            "position_order": "random" if self.order_random_radio.isChecked() else "first",
            "swap_side_each_position": self.swap_side_each_position_check.isChecked(),

            # 時間設定
            "time_mode": time_mode,

            "main_time_common": main_time_common,
            "black_main_time_hour": black_main_hour,
            "black_main_time_min": black_main_min,
            "white_main_time_hour": white_main_hour,
            "white_main_time_min": white_main_min,

            "byoyomi_common": byoyomi_common,
            "black_byoyomi_ms": black_byoyomi_ms,
            "white_byoyomi_ms": white_byoyomi_ms,

            # 互換用。古いMatchClockがまだsecを読んでいても落ちないように残す。
            "black_byoyomi_sec": black_byoyomi_ms // 1000,
            "white_byoyomi_sec": white_byoyomi_ms // 1000,

            "increment_common": increment_common,
            "black_increment_ms": black_increment_ms,
            "white_increment_ms": white_increment_ms,

            # 互換用
            "black_increment_sec": black_increment_ms // 1000,
            "white_increment_sec": white_increment_ms // 1000,

            "max_moves_enabled": self.max_moves_check.isChecked(),
            "max_moves": self.max_moves_spin.value(),
            "lose_on_time": self.lose_on_time_check.isChecked(),

            "continuous_enabled": self.continuous_check.isChecked(),
            "continuous_games": self.continuous_games_spin.value(),
            "swap_side_each_game": self.swap_side_each_game_check.isChecked(),

            "autosave": self._match_autosave,
        }

    def _start_position_mode(self) -> str:
        if self.start_current_radio.isChecked():
            return "current"
        if self.start_file_radio.isChecked():
            return "position_file"
        return "initial"

    def _time_mode(self) -> str:
        if self.byoyomi_radio.isChecked():
            return "byoyomi"
        if self.increment_radio.isChecked():
            return "increment"
        if self.no_time_radio.isChecked():
            return "none"
        return "main_time"
