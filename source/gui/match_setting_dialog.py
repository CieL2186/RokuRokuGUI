from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from stat import S_ISDIR
from threading import Thread

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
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
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from source.gui.ui_style import dialog_spacing, typography
from source.controller.end_settings import Adjudication, EndSettings
from source.controller.match_controller import AI_MOVE_MIN_MS_VALUES
from source.gui.ai_move_preferences import DEFAULT_AI_MOVE_MIN_MS
from source.gui.kifu_dialogs import KifuDialogs
from source.gui.match_time_settings import MatchTimeSettings, TimeSettingsDraft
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


class SettingsInputError(ValueError):
    def __init__(self, message: str, field: QWidget) -> None:
        super().__init__(message)
        self.field = field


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
        self._experimental_load_error = ""
        self._edit_baseline: tuple[TimeSettingsDraft, list[tuple[QWidget, Callable, object]]] | None = None
        self._directory_check: Future | None = None
        self._directory_choice: AutosaveSettings | None = None
        self._directory_timer = QTimer(self)
        self._directory_timer.setInterval(20)
        self._directory_timer.timeout.connect(self._directory_checked)
        self._setup_ui()
        self._connect_signals()
        self._refresh_enabled_state()

    def _setup_ui(self) -> None:
        root_layout = QVBoxLayout(self)
        dialog_spacing(root_layout)
        self.tabs = QTabWidget()
        root_layout.addWidget(self.tabs, 1)

        self.basic_tab, basic = self._add_tab("基本")
        self.details_tab, details = self._add_tab("詳細")
        self.wdl_tab, wdl = self._add_tab("試験的WDL")
        basic.addWidget(self._create_players_group())
        self.time_settings = MatchTimeSettings()
        basic.addWidget(self.time_settings)
        basic.addWidget(self._create_search_group())
        summary = QHBoxLayout()
        self.start_position_summary = self._wrapped_label()
        summary.addWidget(self.start_position_summary, 1)
        self.start_position_details_button = QPushButton("開始局面の詳細…")
        summary.addWidget(self.start_position_details_button)
        basic.addLayout(summary)
        basic.addStretch()

        details.addWidget(self._create_end_group())
        details.addWidget(self._create_start_position_group())
        details.addWidget(self._create_match_option_group())
        details.addWidget(self._create_kifu_save_group())
        details.addWidget(self._create_continuous_group())
        details.addStretch()

        wdl.addWidget(self._create_experimental_group())
        wdl.addStretch()

        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )

        start_button = button_box.button(QDialogButtonBox.StandardButton.Ok)
        self._start_button = start_button
        cancel_button = button_box.button(QDialogButtonBox.StandardButton.Cancel)

        if start_button is not None:
            start_button.setText("対局開始")

        if cancel_button is not None:
            cancel_button.setText("キャンセル")

        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        root_layout.addWidget(button_box)

    def _add_tab(self, title: str) -> tuple[QScrollArea, QVBoxLayout]:
        area = QScrollArea()
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        area.setWidget(content)
        self.tabs.addTab(area, title)
        return area, layout

    @staticmethod
    def _wrapped_label(text: str = "") -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        return label

    def _create_players_group(self) -> QGroupBox:
        group = QGroupBox("対局者")
        layout = QGridLayout(group)
        layout.setColumnStretch(2, 1)
        (self.black_human_radio, self.black_engine_radio, self.black_name_edit,
         self.black_engine_combo, self.black_engine_button) = self._add_player_rows(layout, 0, "先手")
        (self.white_human_radio, self.white_engine_radio, self.white_name_edit,
         self.white_engine_combo, self.white_engine_button) = self._add_player_rows(layout, 2, "後手")
        return group

    @staticmethod
    def _add_player_rows(layout: QGridLayout, row: int, seat: str) -> tuple[
        QRadioButton, QRadioButton, QLineEdit, QComboBox, QPushButton,
    ]:
        choices = QWidget()
        options = QHBoxLayout(choices)
        options.setContentsMargins(0, 0, 0, 0)
        human = QRadioButton("人間")
        engine = QRadioButton("エンジン")
        human.setAccessibleName(f"{seat} 人間")
        engine.setAccessibleName(f"{seat} エンジン")
        options.addWidget(human)
        options.addWidget(engine)
        engine.setChecked(True)
        name = QLineEdit()
        name.setPlaceholderText("名前（任意）")
        name.setAccessibleName(f"{seat}の名前")
        engine_path = QComboBox()
        engine_path.setEditable(True)
        engine_path.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        engine_path.setAccessibleName(f"{seat}のエンジン")
        engine_path.addItem("")
        engine_button = QPushButton("エンジン設定…")
        engine_button.setAccessibleName(f"{seat}のエンジン設定")
        layout.addWidget(QLabel(seat), row, 0)
        layout.addWidget(choices, row, 1)
        layout.addWidget(name, row, 2, 1, 2)
        layout.addWidget(engine_path, row + 1, 1, 1, 2)
        layout.addWidget(engine_button, row + 1, 3)
        return human, engine, name, engine_path, engine_button

    def _create_search_group(self) -> QGroupBox:
        self.search_group = QGroupBox("AI探索条件")
        layout = QGridLayout(self.search_group)
        self.search_common_check = QCheckBox("先手・後手共通")
        self.search_common_check.setChecked(True)
        layout.addWidget(self.search_common_check, 0, 0, 1, 4)
        layout.setColumnStretch(1, 1)
        layout.setColumnStretch(3, 1)

        self._search_rows: dict[str, tuple[QLabel, QComboBox, dict[SearchMode, QLineEdit]]] = {}
        self._search_value_labels: dict[str, QLabel] = {}
        for row, (key, label_text) in enumerate((("common", "共通"), ("black", "先手"), ("white", "後手")), start=1):
            label = QLabel(label_text)
            mode_combo = QComboBox()
            mode_combo.setAccessibleName(f"{label_text}の探索方式")
            for mode, mode_label in SEARCH_MODE_LABELS.items():
                mode_combo.addItem(mode_label, mode)
            label.setBuddy(mode_combo)
            value_label = QLabel()
            value_layout = QHBoxLayout()
            inputs = {}
            layout.addWidget(label, row, 0)
            layout.addWidget(mode_combo, row, 1)
            layout.addWidget(value_label, row, 2)
            layout.addLayout(value_layout, row, 3)
            for mode, (default, _, _) in SEARCH_VALUE_LIMITS.items():
                field = QLineEdit(str(default))
                field.setAlignment(Qt.AlignmentFlag.AlignRight)
                field.setAccessibleName(f"{label_text}の{SEARCH_MODE_LABELS[mode]}")
                value_layout.addWidget(field)
                inputs[mode] = field
            self._search_rows[key] = (label, mode_combo, inputs)
            self._search_value_labels[key] = value_label

        self.search_monitor_label = QLabel("通信監視上限（分）")
        self.search_monitor_edit = QLineEdit(str(DEFAULT_SEARCH_RESPONSE_LIMIT_MINUTES))
        self.search_monitor_edit.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.search_monitor_label.setBuddy(self.search_monitor_edit)
        self.search_monitor_edit.setToolTip("固定深さ・固定ノード数の応答を待つ上限です。指定する深さやノード数は変わりません。")
        layout.addWidget(self.search_monitor_label, 4, 0, 1, 3)
        layout.addWidget(self.search_monitor_edit, 4, 3)

        self.search_error_label = self._wrapped_label()
        typography(self.search_error_label, bold=True)
        layout.addWidget(self.search_error_label, 5, 0, 1, 4)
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
        self.position_file_label.setBuddy(self.position_file_edit)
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

        notice = self._wrapped_label(
            "現在の局面、局面集とその順序・先後交換は、通常対局の進行には未接続です。"
            "開始局面の指定と先後交換は試験的WDLの条件照合に使います。"
        )
        layout.addWidget(notice, 0, 0, 1, 2)
        layout.addWidget(self.start_initial_radio, 1, 0)
        layout.addWidget(self.initial_position_combo, 1, 1)

        layout.addWidget(self.start_current_radio, 2, 0, 1, 2)
        layout.addWidget(self.start_file_radio, 3, 0, 1, 2)

        layout.addWidget(self.position_file_label, 4, 0)
        layout.addWidget(self.position_file_edit, 4, 1)
        layout.addWidget(self.position_file_button, 5, 1)

        layout.addWidget(self.order_group, 6, 0, 1, 2)
        layout.addWidget(self.swap_side_each_position_check, 7, 0, 1, 2)

        return group

    def _create_end_group(self) -> QGroupBox:
        group = QGroupBox("終局条件")
        layout = QFormLayout(group)
        layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.repetition_adjudication_combo = QComboBox()
        self.mutual_entry_check = QCheckBox("相入玉による自動終局")
        self.mutual_entry_plies_edit = QLineEdit("20")
        self.mutual_entry_adjudication_combo = QComboBox()
        for combo in (self.repetition_adjudication_combo, self.mutual_entry_adjudication_combo):
            for method in Adjudication:
                combo.addItem(method.value, method)
            combo.currentIndexChanged.connect(self._refresh_end_state)
        self.impasse_scoring_check = QCheckBox("持将棋の点数判定")
        self.impasse_threshold_edit = QLineEdit("14")
        self.restart_mode_combo = QComboBox()
        self.restart_mode_combo.addItem("確認", False)
        self.restart_mode_combo.addItem("自動", True)
        self.restart_limit_edit = QLineEdit("3")
        self.end_error_label = self._wrapped_label()
        typography(self.end_error_label, bold=True)
        layout.addRow("千日手（同一局面4回）", self.repetition_adjudication_combo)
        layout.addRow(self.mutual_entry_check)
        layout.addRow("相入玉の継続手数", self.mutual_entry_plies_edit)
        layout.addRow("相入玉の裁定", self.mutual_entry_adjudication_combo)
        layout.addRow(self.impasse_scoring_check)
        layout.addRow("持将棋の基準点", self.impasse_threshold_edit)
        layout.addRow("指し直しの開始", self.restart_mode_combo)
        layout.addRow("自動指し直しの上限", self.restart_limit_edit)
        layout.addRow(self.end_error_label)
        self.mutual_entry_check.toggled.connect(self._refresh_end_state)
        self.impasse_scoring_check.toggled.connect(self._refresh_end_state)
        self.restart_mode_combo.currentIndexChanged.connect(self._refresh_end_state)
        for field in (self.mutual_entry_plies_edit, self.impasse_threshold_edit, self.restart_limit_edit):
            field.textChanged.connect(self.end_error_label.clear)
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
        try:
            EndSettings.from_mapping(settings)
        except ValueError as exc:
            field = (self.repetition_adjudication_combo if settings["repetition_adjudication"] == Adjudication.IMPASSE
                     else self.mutual_entry_adjudication_combo)
            raise SettingsInputError(str(exc), field) from exc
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

        layout.addWidget(self._wrapped_label("手数上限は通常対局の進行には未接続です。試験的WDLの条件照合に使います。"),
                         1, 0, 1, 3)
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
        self.continuous_games_label.setBuddy(self.continuous_games_spin)

        self.swap_side_each_game_check = QCheckBox("対局ごとに手番を入れ替え")
        self.swap_side_each_game_check.setChecked(True)

        layout.addWidget(self._wrapped_label("連続対局は通常対局の進行には未接続です。試験的WDLの条件照合に使います。"),
                         0, 0, 1, 3)
        layout.addWidget(self.continuous_check, 1, 0, 1, 3)
        layout.addWidget(self.continuous_games_label, 2, 0)
        layout.addWidget(self.continuous_games_spin, 2, 1)
        layout.addWidget(self.swap_side_each_game_check, 3, 0, 1, 3)

        return group

    def _create_kifu_save_group(self) -> QGroupBox:
        group = QGroupBox("棋譜自動保存")
        layout = QGridLayout()
        group.setLayout(layout)

        self.auto_save_check = QCheckBox("棋譜自動保存")
        self.save_dir_label = QLabel("保存場所")
        self.save_dir_edit = QLineEdit()
        self.save_dir_label.setBuddy(self.save_dir_edit)
        self.save_dir_button = QPushButton("保存場所指定...")

        self.kifu_format_label = QLabel("棋譜形式")
        self.kifu_format_combo = QComboBox()
        self.kifu_format_label.setBuddy(self.kifu_format_combo)
        self.kifu_format_combo.addItem("追加情報付きKI2", Ki2OutputFormat.ENRICHED.value)
        self.kifu_format_combo.addItem("基本KI2", Ki2OutputFormat.BASIC.value)
        self.save_interrupted_check = QCheckBox("中断した対局も保存")
        self.autosave_hint = self._wrapped_label()
        self.autosave_error_label = self._wrapped_label()
        typography(self.autosave_error_label, bold=True)

        layout.setColumnStretch(1, 1)
        layout.addWidget(self.auto_save_check, 0, 0, 1, 3)
        layout.addWidget(self.save_dir_label, 1, 0)
        layout.addWidget(self.save_dir_edit, 1, 1)
        layout.addWidget(self.save_dir_button, 1, 2)

        layout.addWidget(self.kifu_format_label, 2, 0)
        layout.addWidget(self.kifu_format_combo, 2, 1)
        layout.addWidget(self.save_interrupted_check, 3, 0, 1, 3)
        layout.addWidget(self.autosave_hint, 4, 0, 1, 3)
        layout.addWidget(self.autosave_error_label, 5, 0, 1, 3)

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
        self.start_position_details_button.clicked.connect(
            lambda: self._focus_setting(self.details_tab, self.start_initial_radio)
        )
        self.initial_position_combo.currentIndexChanged.connect(self._refresh_start_position_summary)
        self.tabs.currentChanged.connect(self._refresh_experimental_preview)
        self.save_dir_button.clicked.connect(self._select_save_dir)
        self.save_dir_edit.textChanged.connect(self.autosave_error_label.clear)
        self.auto_save_check.toggled.connect(self.autosave_error_label.clear)
        self.kifu_format_combo.currentIndexChanged.connect(self._refresh_enabled_state)
        self.time_settings.mode_combo.currentIndexChanged.connect(self.search_error_label.clear)
        self.search_common_check.toggled.connect(self._refresh_search_state)
        self.search_monitor_edit.textChanged.connect(self.search_error_label.clear)
        for _, mode_combo, inputs in self._search_rows.values():
            mode_combo.currentIndexChanged.connect(self._refresh_search_state)
            for field in inputs.values():
                field.textChanged.connect(self.search_error_label.clear)

    def _refresh_enabled_state(self) -> None:
        self._refresh_search_state()
        self._refresh_start_position_summary()
        for human, engine, combo, button in (
            (self.black_human_radio, self.black_engine_radio, self.black_engine_combo, self.black_engine_button),
            (self.white_human_radio, self.white_engine_radio, self.white_engine_combo, self.white_engine_button),
        ):
            selected = engine.isChecked()
            for radio in (human, engine):
                radio.setFocusPolicy(Qt.FocusPolicy.StrongFocus if radio.isChecked() else Qt.FocusPolicy.ClickFocus)
            combo.setVisible(selected)
            button.setVisible(selected)
        has_ai = bool(self._active_search_rows())
        self.ai_move_min_combo.setEnabled(has_ai)
        self.ai_move_min_label.setEnabled(has_ai)
        autosave = self.auto_save_check.isChecked()
        for widget in (self.save_dir_edit, self.save_dir_button, self.kifu_format_combo, self.save_interrupted_check):
            widget.setEnabled(autosave)
        basic = self.kifu_format_combo.currentData() == Ki2OutputFormat.BASIC.value
        self.autosave_hint.setVisible(autosave)
        self.autosave_hint.setText("配置完了局のみ保存し、配置手順や時計などの追加情報を省略します。" if basic else
                                   "配置途中の終局は配置棋譜（.rrkifu）で保存します。")

    def _refresh_start_position_summary(self) -> None:
        mode = self._start_position_mode()
        text = f"開始局面  標準の配置開始（{self.initial_position_combo.currentText()}）"
        if mode != "initial":
            selected = self.start_current_radio if mode == "current" else self.start_file_radio
            text += f"。選択中の「{selected.text()}」は進行に未接続です。"
        self.start_position_summary.setText(text)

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
        self.search_group.setVisible(bool(active_rows))
        self.search_group.setEnabled(bool(active_rows))
        self.search_common_check.setVisible(len(active_rows) == 2)
        self.search_common_check.setEnabled(len(active_rows) == 2)
        uses_monitor = False
        for key, (label, mode_combo, inputs) in self._search_rows.items():
            active = key in active_rows.values()
            label.setVisible(active)
            mode_combo.setVisible(active)
            mode_combo.setEnabled(active)
            selected = mode_combo.currentData()
            value_label = self._search_value_labels[key]
            value_label.setVisible(active and selected in inputs)
            if selected in inputs:
                value_label.setText({
                    SearchMode.DEPTH: "深さ", SearchMode.NODES: "ノード数", SearchMode.MOVETIME: "思考時間（ms）",
                }[selected])
                value_label.setBuddy(inputs[selected])
            for mode, field in inputs.items():
                used = active and selected == mode
                field.setVisible(used)
                field.setEnabled(used)
            uses_monitor = uses_monitor or (active and selected in FIXED_WORK_MODES)
        self.search_monitor_label.setEnabled(uses_monitor)
        self.search_monitor_label.setVisible(uses_monitor)
        self.search_monitor_edit.setEnabled(uses_monitor)
        self.search_monitor_edit.setVisible(uses_monitor)
        self.search_error_label.clear()

    @staticmethod
    def _read_search_integer(field: QLineEdit, label: str, minimum: int, maximum: int) -> int:
        text = field.text().strip()
        try:
            value = int(text) if text.isdecimal() else 0
        except ValueError:
            value = 0
        if not minimum <= value <= maximum:
            raise SettingsInputError(f"{label}は {minimum}〜{maximum} の整数で入力してください。", field)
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
            label, mode_combo, inputs = self._search_rows[key]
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
                raise SettingsInputError(f"{label.text()}の探索設定。{exc}", mode_combo) from exc

        return {f"{side}_search_settings": settings_by_row[key] for side, key in active_rows.items()}

    def _create_experimental_group(self) -> QGroupBox:
        group = QGroupBox("試験条件")
        layout = QVBoxLayout(group)
        self.experimental_wdl_check = QCheckBox("条件を確認し、この対局だけ試験的WDLを要求する")
        self.experimental_manifest_button = QPushButton("試験用マニフェストを選ぶ…")
        self.experimental_manifest_label = self._wrapped_label()
        self.experimental_preset_check = QCheckBox("この対局に配布プリセット C0001 を使う")
        self.experimental_wdl_plan = self._wrapped_label()
        self.experimental_wdl_note = self._wrapped_label()
        self.experimental_wdl_description = self._wrapped_label()
        for widget in (self.experimental_manifest_button, self.experimental_manifest_label,
                       self.experimental_preset_check, self.experimental_wdl_plan, self.experimental_wdl_note,
                       self.experimental_wdl_description, self.experimental_wdl_check):
            layout.addWidget(widget)
        self.experimental_manifest_button.clicked.connect(self._choose_experimental_manifest)
        self.experimental_preset_check.toggled.connect(self._refresh_experimental_preview)
        self.experimental_wdl_check.toggled.connect(self._refresh_experimental_preview)
        self.reset_experimental_wdl()
        return group

    def reset_experimental_wdl(self) -> None:
        self._experimental_manifest = None
        self._experimental_load_error = ""
        self.experimental_wdl_check.setChecked(False)
        self.experimental_preset_check.setChecked(False)
        self.experimental_preset_check.hide()
        self.experimental_manifest_label.setText("マニフェスト未選択")
        self.experimental_manifest_label.setToolTip("")
        self._refresh_experimental_preview()

    def _choose_experimental_manifest(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "試験用マニフェスト", "", "JSON (*.json)")
        if path:
            self.set_experimental_manifest(Path(path))

    def set_experimental_manifest(self, path: Path) -> None:
        self.reset_experimental_wdl()
        self.experimental_manifest_label.setText(f"選択ファイル  {path.name}")
        self.experimental_manifest_label.setToolTip(str(path))
        try:
            self._experimental_manifest = load_experimental_manifest(path)
        except (ValueError, OSError, RecursionError) as exc:
            self._experimental_load_error = f"試験用マニフェストを確認できません。{exc}"
        else:
            self.experimental_preset_check.setVisible(self._experimental_manifest.reference is not None)
        self._refresh_experimental_preview()

    def _refresh_experimental_preview(self) -> None:
        manifest = self._experimental_manifest
        plan = ""
        if manifest is not None and manifest.reference is not None and self.experimental_preset_check.isChecked():
            prefix = " ".join(move.to_usi() for move in manifest.reference.prefix)
            plan = f"照合後に適用予定\n{REFERENCE_CONDITIONS}\n指定配置  {prefix}"
        elif manifest is not None and manifest.reference is None:
            plan = EXPERIMENTAL_CONDITIONS
        self.experimental_wdl_plan.setText(plan)
        self.experimental_wdl_plan.setVisible(bool(plan))
        self.search_group.setTitle("AI探索条件（通常設定）" if self.experimental_preset_check.isChecked()
                                   else "AI探索条件")

        description = "試験値は配置5〜12手目の完了PV1の参考値です。正式な統計的WDLの対応条件は0件です。"
        if manifest is not None:
            description += f"\n{manifest.source.accuracy}"
        self.experimental_wdl_description.setText(description)

        note = self._experimental_load_error
        if self.experimental_wdl_check.isChecked() or self.experimental_preset_check.isChecked():
            try:
                reason = self._experimental_problem()
            except SettingsInputError:
                reason = "基本・詳細タブの通常対局設定に入力エラーがあります。"
            if reason:
                note = f"設定条件の不一致  {reason}"
            else:
                note = (
                    "設定条件は一致しました。対局準備時に両席のエンジン・評価ファイルを照合します。"
                    "\nエンジンの照合が通らない場合は、基本タブの通常探索条件で対局します。"
                )
        self.experimental_wdl_note.setText(note)

    def _experimental_problem(self) -> str:
        manifest = self.experimental_manifest
        if manifest is None:
            return self._experimental_load_error or "試験用マニフェストを選び、配布プリセットを指定してください。"
        settings = self.get_settings()
        return manifest.match_problem(settings, EndSettings.from_mapping(settings))

    @property
    def experimental_manifest(self) -> ExperimentalWDLManifest | None:
        manifest = self._experimental_manifest
        if manifest is not None and manifest.reference is not None:
            return manifest if self.experimental_preset_check.isChecked() else None
        return manifest if self.experimental_wdl_check.isChecked() else None

    def _focus_setting(self, page: QScrollArea, field: QWidget) -> None:
        self.tabs.setCurrentWidget(page)
        field.setFocus()
        page.ensureWidgetVisible(field)

    def accept(self) -> None:
        if self._directory_check is not None and not self._directory_check.done():
            return
        try:
            self._get_end_settings()
        except SettingsInputError as exc:
            self.end_error_label.setText(f"入力エラー　{exc}")
            self._focus_setting(self.details_tab, exc.field)
            self.details_tab.ensureWidgetVisible(self.end_error_label)
            return
        try:
            self._get_search_settings(self.time_settings.mode)
        except SettingsInputError as exc:
            self.search_error_label.setText(f"入力エラー　{exc}")
            self._focus_setting(self.basic_tab, exc.field)
            self.basic_tab.ensureWidgetVisible(self.search_error_label)
            return
        if self.experimental_wdl_check.isChecked() or self.experimental_preset_check.isChecked():
            reason = self._experimental_problem()
            if reason:
                field = self.experimental_manifest_button
                if self._experimental_manifest is not None:
                    field = (self.experimental_preset_check if self._experimental_manifest.reference is not None
                             else self.experimental_wdl_check)
                self._focus_setting(self.wdl_tab, field)
                self.experimental_wdl_note.setText(reason + "　通常対局は試験のチェックを外して開始できます。")
                self.wdl_tab.ensureWidgetVisible(self.experimental_wdl_note)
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
        self.autosave_error_label.clear()
        self.auto_save_check.setChecked(choice.enabled)
        self.save_dir_edit.setText(str(choice.directory) if choice.directory else "")
        self.kifu_format_combo.setCurrentIndex(self.kifu_format_combo.findData(choice.format.value))
        self.save_interrupted_check.setChecked(choice.interrupted)

    def load_ai_move_min_ms(self, minimum: int) -> None:
        self.ai_move_min_combo.setCurrentIndex(self.ai_move_min_combo.findData(minimum))

    def begin_edit(self) -> None:
        self.tabs.setCurrentWidget(self.basic_tab)
        self.basic_tab.verticalScrollBar().setValue(0)
        fields = []
        ordinary_widgets = self.basic_tab.widget().findChildren(QWidget) + self.details_tab.widget().findChildren(QWidget)
        for widget in ordinary_widgets:
            if self.time_settings.isAncestorOf(widget):
                continue
            if isinstance(widget, (QCheckBox, QRadioButton)):
                fields.append((widget, widget.setChecked, widget.isChecked()))
            elif isinstance(widget, QComboBox):
                if widget.isEditable():
                    fields.append((widget, widget.setEditText, widget.currentText()))
                else:
                    fields.append((widget, widget.setCurrentIndex, widget.currentIndex()))
            elif isinstance(widget, QSpinBox):
                fields.append((widget, widget.setValue, widget.value()))
            elif isinstance(widget, QLineEdit) and not isinstance(widget.parentWidget(), (QComboBox, QSpinBox)):
                fields.append((widget, widget.setText, widget.text()))
        self._edit_baseline = self.time_settings.capture_draft(), fields

    def commit_edit(self) -> None:
        self._edit_baseline = None

    def discard_edit(self) -> None:
        if self._edit_baseline is None:
            return
        time_draft, fields = self._edit_baseline
        self._edit_baseline = None
        self.time_settings.restore_draft(time_draft)
        for widget, set_value, value in fields:
            with QSignalBlocker(widget):
                set_value(value)
        self._match_autosave = self._autosave_defaults
        self.autosave_to_remember = None
        self.autosave_error_label.clear()
        self._refresh_end_state()
        self._refresh_enabled_state()

    def reject(self) -> None:
        self._directory_choice = None
        self._directory_timer.stop()
        self._directory_check = None
        self.tabs.setEnabled(True)
        self._start_button.setEnabled(True)
        self.discard_edit()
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
        self.tabs.setEnabled(False)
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
        self.tabs.setEnabled(True)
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
        self.autosave_error_label.setText(f"保存先のエラー　{reason}")
        self._focus_setting(self.details_tab, self.save_dir_edit)
        if KifuDialogs(self).confirm("自動保存先を確認", reason, "今回だけ自動保存なしで開始"):
            self._match_autosave = replace(choice, enabled=False)
            self.autosave_to_remember = None
            super().accept()

    def _accept_autosave(self, choice: AutosaveSettings) -> None:
        if (choice.enabled and choice.format is Ki2OutputFormat.BASIC
                and choice.basic_approval_version != BASIC_APPROVAL_VERSION):
            self._focus_setting(self.details_tab, self.kifu_format_combo)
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

    def get_settings(self) -> dict[str, object]:
        black_ai = self.black_engine_radio.isChecked()
        white_ai = self.white_engine_radio.isChecked()
        return {
            **self.time_settings.settings(),
            **self._get_search_settings(self.time_settings.mode),
            **self._get_end_settings(),
            "ai_move_min_ms": self.ai_move_min_combo.currentData(),
            "show_game_result": self.show_game_result_check.isChecked(),
            "black_player": "AI" if black_ai else "Human",
            "black_name": self.black_name_edit.text().strip(),
            "black_engine_path": self.black_engine_combo.currentText().strip() if black_ai else "",

            "white_player": "AI" if white_ai else "Human",
            "white_name": self.white_name_edit.text().strip(),
            "white_engine_path": self.white_engine_combo.currentText().strip() if white_ai else "",

            "start_position_mode": self._start_position_mode(),
            "initial_position_type": self.initial_position_combo.currentText(),
            "position_file_path": self.position_file_edit.text().strip(),
            "position_order": "random" if self.order_random_radio.isChecked() else "first",
            "swap_side_each_position": self.swap_side_each_position_check.isChecked(),

            "max_moves_enabled": self.max_moves_check.isChecked(),
            "max_moves": self.max_moves_spin.value(),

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
