from pathlib import Path

from PySide6.QtCore import Qt, QSettings
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from source.gui.ui_style import dialog_spacing, typography
from source.controller.analysis_controller import AnalysisEngine
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings, SEARCH_VALUE_LIMITS, SearchMode
from source.engine.usi_parser import MAX_SEARCH_CANDIDATES


_MODES = {
    AnalysisSearchMode.MOVETIME: ("固定思考時間", " ms"),
    AnalysisSearchMode.DEPTH: ("固定探索深さ", ""),
    AnalysisSearchMode.NODES: ("固定ノード数", ""),
    AnalysisSearchMode.INFINITE: ("無制限", ""),
}


def load_analysis_settings(settings: QSettings) -> tuple[AnalysisEngine, AnalysisSearchSettings]:
    engine = AnalysisEngine(settings.value("analysis/enginePath", "", type=str))
    try:
        mode = AnalysisSearchMode(settings.value("analysis/searchMode", "movetime", type=str))
        multipv = int(settings.value("analysis/multipv", "3", type=str))
        saved = settings.value("analysis/searchValue", "", type=str)
        return engine, AnalysisSearchSettings(mode, int(saved) if saved and mode is not AnalysisSearchMode.INFINITE else None,
                                              multipv)
    except (TypeError, ValueError):
        return engine, AnalysisSearchSettings()


def store_analysis_settings(settings: QSettings, engine: AnalysisEngine, search: AnalysisSearchSettings) -> None:
    settings.setValue("analysis/enginePath", engine.path)
    settings.setValue("analysis/searchMode", search.mode.value)
    settings.setValue("analysis/searchValue", search.value if search.value is not None else "")
    settings.setValue("analysis/multipv", search.multipv)


class AnalysisSettingsDialog(QDialog):
    def __init__(self, parent: QWidget, engine: AnalysisEngine, search: AnalysisSearchSettings,
                 *, finite_only: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle("AI検討の設定")
        self.resize(530, 0)
        self._original_engine = engine
        self._mode = search.mode
        self._values = {mode: AnalysisSearchSettings(mode).value for mode in _MODES}
        self._values[search.mode] = search.value
        self.selection: tuple[AnalysisEngine, AnalysisSearchSettings] | None = None

        layout = QVBoxLayout(self)
        dialog_spacing(layout)
        form = self.form = QFormLayout()
        form.setSpacing(8)
        layout.addLayout(form)
        self.engine_path = QLineEdit(engine.path, self)
        self.engine_path.setPlaceholderText("66将棋対応のUSI実行ファイル")
        self.engine_path.setToolTip(engine.path)
        self.engine_path.textChanged.connect(self.engine_path.setToolTip)
        self.engine_path.setAccessibleName("エンジンの実行ファイル")
        browse = QPushButton("参照…", self)
        browse.clicked.connect(self._choose_engine)
        path_row = QHBoxLayout()
        path_row.addWidget(self.engine_path, 1)
        path_row.addWidget(browse)
        form.addRow("エンジン", path_row)
        self.mode = QComboBox(self)
        for mode, (label, _) in _MODES.items():
            if not finite_only or mode is not AnalysisSearchMode.INFINITE:
                self.mode.addItem(label, mode.value)
        self.mode.setCurrentIndex(self.mode.findData(search.mode.value))
        form.addRow("探索条件", self.mode)
        self.value = QSpinBox(self)
        form.addRow("指定値", self.value)
        self.multipv = QSpinBox(self)
        self.multipv.setRange(1, MAX_SEARCH_CANDIDATES)
        self.multipv.setValue(search.multipv)
        form.addRow("候補数", self.multipv)
        self.message = QLabel("動作確認済みの66将棋エンジンを選んでください。", self)
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.message)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("適用")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("キャンセル")
        buttons.accepted.connect(self._apply)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._show_value()
        self.mode.currentIndexChanged.connect(self._change_mode)

    def _show_value(self) -> None:
        finite = self._mode is not AnalysisSearchMode.INFINITE
        self.value.setEnabled(finite)
        if finite:
            _, minimum, maximum = SEARCH_VALUE_LIMITS[SearchMode(self._mode.value)]
            self.value.setSpecialValueText("")
            self.value.setRange(minimum, maximum)
            self.value.setSuffix(_MODES[self._mode][1])
            self.value.setValue(self._values[self._mode])
        else:
            self.value.setSuffix("")
            self.value.setRange(0, 0)
            self.value.setSpecialValueText("―")

    def _change_mode(self) -> None:
        if self._mode is not AnalysisSearchMode.INFINITE:
            self._values[self._mode] = self.value.value()
        self._mode = AnalysisSearchMode(self.mode.currentData())
        self._show_value()

    def _choose_engine(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "検討エンジンを選択", self.engine_path.text(),
                                              "実行ファイル (*.exe);;すべてのファイル (*)")
        if path:
            self.engine_path.setText(path)

    def _apply(self) -> None:
        path = self.engine_path.text().strip()
        if not path or not Path(path).is_file():
            self.message.setText("入力エラー　エンジンの実行ファイルを選んでください。")
            typography(self.message, bold=True)
            self.engine_path.setFocus()
            return
        engine = self._original_engine if path == self._original_engine.path else AnalysisEngine(str(Path(path).absolute()))
        value = None if self._mode is AnalysisSearchMode.INFINITE else self.value.value()
        self.selection = engine, AnalysisSearchSettings(self._mode, value, self.multipv.value())
        self.accept()
