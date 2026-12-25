from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QGroupBox, QHBoxLayout, QLabel, QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)

from source.controller.match_clock import MatchClock


TIME_MODES = {
    "none": ("時間制限なし", ()),
    "main_time": ("持ち時間のみ", ("main_time",)),
    "byoyomi": ("秒読み（持ち時間なし）", ("byoyomi",)),
    "increment": ("1手ごとの加算（フィッシャー）", ("main_time", "increment")),
}
_FIELD_LABELS = {
    "main_time": "持ち時間",
    "byoyomi": "秒読み時間",
    "increment": "加算時間",
}
_SEATS = ("black", "white")
_SCOPES = {"common": "", "black": "先手の", "white": "後手の"}


@dataclass(frozen=True)
class TimeSettingsDraft:
    mode: str
    common: bool
    lose_on_time: bool
    values: dict[tuple[str, str], tuple[int, ...]]
    displayed_common: dict[str, bool]
    edited: frozenset[tuple[str, bool]]


class MatchTimeSettings(QGroupBox):
    def __init__(self, parent=None) -> None:
        super().__init__("時間設定", parent)
        layout = QVBoxLayout(self)
        mode_row = QHBoxLayout()
        self.mode_combo = QComboBox()
        for mode, (label, _) in TIME_MODES.items():
            self.mode_combo.addItem(label, mode)
        mode_label = QLabel("時間方式")
        mode_label.setBuddy(self.mode_combo)
        mode_row.addWidget(mode_label)
        mode_row.addWidget(self.mode_combo, 1)
        layout.addLayout(mode_row)

        self.common_check = QCheckBox("先手・後手共通")
        self.lose_on_time_check = QCheckBox("時間切れを負けにする")
        layout.addWidget(self.common_check)
        self._rows: dict[tuple[str, str], tuple[QWidget, tuple[QSpinBox, ...]]] = {}
        self._edited: set[tuple[str, bool]] = set()
        self._displayed_common: dict[str, bool] = {}
        for scope, prefix in _SCOPES.items():
            for field, label in _FIELD_LABELS.items():
                row = QWidget()
                row_layout = QHBoxLayout(row)
                row_layout.setContentsMargins(0, 0, 0, 0)
                row_label = QLabel(prefix + label)
                row_layout.addWidget(row_label)
                units = (("時間", 99, 1), ("分", 59, 1)) if field == "main_time" else (
                    ("分", 59, 1), ("秒", 59, 1), ("ms", 999, 100),
                )
                inputs = []
                for unit, maximum, step in units:
                    spin = QSpinBox()
                    spin.setRange(0, maximum)
                    spin.setSingleStep(step)
                    spin.setSuffix(f" {unit}")
                    spin.setAccessibleName(f"{row_label.text()}（{unit}）")
                    key = (field, scope == "common")
                    spin.valueChanged.connect(lambda _, key=key: self._edited.add(key))
                    spin.lineEdit().textEdited.connect(lambda _, key=key: self._edited.add(key))
                    row_layout.addWidget(spin)
                    inputs.append(spin)
                row_label.setBuddy(inputs[0])
                row_layout.addStretch()
                self._rows[field, scope] = row, tuple(inputs)
                layout.addWidget(row)
        layout.addWidget(self.lose_on_time_check)

        self.mode_combo.currentIndexChanged.connect(self._refresh_rows)
        self.common_check.toggled.connect(self._refresh_rows)
        self.load_settings({"time_mode": "main_time", "main_time_min": 10,
                            "byoyomi_sec": 5, "increment_sec": 1})
        self._edited.clear()
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)

    @property
    def mode(self) -> str:
        return self.mode_combo.currentData()

    def _value(self, field: str, scope: str) -> tuple[int, ...]:
        return tuple(spin.value() for spin in self._rows[field, scope][1])

    def _set_value(self, field: str, scope: str, values: tuple[int, ...]) -> None:
        for spin, value in zip(self._rows[field, scope][1], values):
            with QSignalBlocker(spin):
                spin.setValue(value)

    def _refresh_rows(self) -> None:
        _, active_fields = TIME_MODES[self.mode]
        common = self.common_check.isChecked()
        for field in active_fields:
            if self._displayed_common[field] == common:
                continue
            if (field, common) not in self._edited:
                if common:
                    self._set_value(field, "common", self._value(field, "black"))
                else:
                    value = self._value(field, "common")
                    for side in _SEATS:
                        self._set_value(field, side, value)
            self._displayed_common[field] = common

        for (field, scope), (row, _) in self._rows.items():
            active = field in active_fields and (scope == "common") == common
            row.setVisible(active)
            row.setEnabled(active)
        for check in (self.common_check, self.lose_on_time_check):
            check.setVisible(bool(active_fields))
            check.setEnabled(bool(active_fields))

    def settings(self) -> dict[str, object]:
        common = self.common_check.isChecked()
        settings: dict[str, object] = {
            "time_mode": self.mode,
            "lose_on_time": self.mode != "none" and self.lose_on_time_check.isChecked(),
        }
        for field in TIME_MODES[self.mode][1]:
            settings[f"{field}_common"] = common
            for side in _SEATS:
                values = self._value(field, "common" if common else side)
                if field == "main_time":
                    settings[f"{side}_main_time_hour"], settings[f"{side}_main_time_min"] = values
                else:
                    minutes, seconds, milliseconds = values
                    settings[f"{side}_{field}_ms"] = (minutes * 60 + seconds) * 1000 + milliseconds
                    settings[f"{side}_{field}_sec"] = minutes * 60 + seconds
        return settings

    def capture_draft(self) -> TimeSettingsDraft:
        return TimeSettingsDraft(
            self.mode, self.common_check.isChecked(), self.lose_on_time_check.isChecked(),
            {key: self._value(*key) for key in self._rows},
            self._displayed_common.copy(), frozenset(self._edited),
        )

    def restore_draft(self, draft: TimeSettingsDraft) -> None:
        with QSignalBlocker(self.mode_combo), QSignalBlocker(self.common_check):
            self.mode_combo.setCurrentIndex(self.mode_combo.findData(draft.mode))
            self.common_check.setChecked(draft.common)
        self.lose_on_time_check.setChecked(draft.lose_on_time)
        for (field, scope), values in draft.values.items():
            self._set_value(field, scope, values)
        self._displayed_common = draft.displayed_common.copy()
        self._edited = set(draft.edited)
        self._refresh_rows()

    def load_settings(self, settings: Mapping[str, object]) -> None:
        """Expand older clock settings into the shared and per-seat input rows."""
        clock = MatchClock(dict(settings))
        mode = clock.time_mode if clock.time_mode in TIME_MODES else "none"
        per_seat = {
            "main_time": tuple(divmod(ms // 60_000, 60) for ms in clock.initial_main_ms),
            "byoyomi": tuple(self._split_time(clock.byoyomi_ms[side]) for side in _SEATS),
            "increment": tuple(self._split_time(clock.increment_ms[side]) for side in _SEATS),
        }
        field_common = {
            field: bool(settings.get(f"{field}_common", True)) and values[0] == values[1]
            for field, values in per_seat.items()
        }
        active = TIME_MODES[mode][1]
        common = all(field_common[field] for field in active)
        values = {}
        for field, (black, white) in per_seat.items():
            values[field, "common"] = black
            values[field, "black"] = black
            values[field, "white"] = white
        # In a mixed Fischer setting, keep both effective per-seat budgets on the first edit.
        displayed_common = {field: common if field in active else field_common[field] for field in per_seat}
        edited = frozenset((field, is_common) for field, is_common in displayed_common.items())
        self.restore_draft(TimeSettingsDraft(mode, common, clock.lose_on_time, values, displayed_common, edited))

    @staticmethod
    def _split_time(milliseconds: int) -> tuple[int, int, int]:
        seconds, milliseconds = divmod(milliseconds, 1000)
        minutes, seconds = divmod(seconds, 60)
        return minutes, seconds, milliseconds
