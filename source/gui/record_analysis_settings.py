from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QSpinBox, QWidget

from source.gui.ui_style import typography
from source.controller.analysis_controller import AnalysisEngine
from source.engine.search_limits import AnalysisSearchSettings
from source.gui.analysis_settings_dialog import AnalysisSettingsDialog
from source.kifu.model import PlacementOnlyRecord
from source.kifu.record_analysis import RecordAnalysisRange, RecordAnalysisScope
from source.kifu.replay import PreparedReplay, ReplaySession


def position_text(replay: PreparedReplay, ply: int) -> str:
    session = ReplaySession(replay, ply)
    if session.phase == "配置":
        return f"配置 {ply}手"
    if session.phase_ply == 0 and replay.placement_plies is not None:
        return "配置完了・対局0手"
    return f"対局 {session.phase_ply}手"


class RecordAnalysisSettingsDialog(AnalysisSettingsDialog):
    def __init__(self, parent: QWidget, replay: ReplaySession, engine: AnalysisEngine,
                 settings: AnalysisSearchSettings) -> None:
        super().__init__(parent, engine, settings, finite_only=True)
        self.setWindowTitle("棋譜解析の設定")
        self._replay = replay.prepared
        self.range = RecordAnalysisRange()
        self.scope = QComboBox(self)
        for scope, label, enabled in (
            (RecordAnalysisScope.ALL, "棋譜全体", True),
            (RecordAnalysisScope.PLACEMENT, "配置のみ", self._replay.placement_plies is not None),
            (RecordAnalysisScope.BATTLE, "対局のみ", not isinstance(self._replay.record, PlacementOnlyRecord)),
            (RecordAnalysisScope.RANGE, "指定手数範囲", True),
        ):
            self.scope.addItem(label, scope.value)
            self.scope.model().item(self.scope.count() - 1).setEnabled(enabled)
        self.form.insertRow(1, "解析範囲", self.scope)
        self.first, self.last = QSpinBox(self), QSpinBox(self)
        self.range_text = QLabel()
        self.range_text.setWordWrap(True)
        self.first.setAccessibleName("開始局面")
        self.last.setAccessibleName("終了局面")
        for spin in (self.first, self.last):
            spin.setRange(0, replay.total_plies)
            spin.valueChanged.connect(self._show_range)
        self.first.setValue(replay.ply)
        self.last.setValue(replay.total_plies)
        row = QHBoxLayout()
        row.addWidget(self.first)
        row.addWidget(QLabel("〜"))
        row.addWidget(self.last)
        row.addWidget(self.range_text, 1)
        self.form.insertRow(2, "再生位置", row)
        self.scope.currentIndexChanged.connect(self._show_range)
        self._show_range()

    def _show_range(self) -> None:
        enabled = self.scope.currentData() == RecordAnalysisScope.RANGE.value
        self.first.setEnabled(enabled)
        self.last.setEnabled(enabled)
        if enabled:
            first = position_text(self._replay, self.first.value())
            last = position_text(self._replay, self.last.value())
            self.range_text.setText(f"{first} 〜 {last}")
        else:
            self.range_text.setText("範囲指定で入力")

    def _apply(self) -> None:
        scope = RecordAnalysisScope(self.scope.currentData())
        selected = (RecordAnalysisRange(scope, self.first.value(), self.last.value())
                    if scope is RecordAnalysisScope.RANGE else RecordAnalysisRange(scope))
        try:
            selected.resolve(self._replay)
        except ValueError as exc:
            self.message.setText(f"入力エラー　{exc}")
            typography(self.message, bold=True)
            (self.first if self.first.isEnabled() else self.scope).setFocus()
            return
        self.range = selected
        super()._apply()
