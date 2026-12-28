"""Manual log export dialogs and single-request worker owned by the debug window."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QLabel, QMessageBox

from source.gui.ui_style import dialog_spacing, typography
from source.debug_log_export import (
    ExportFormat, ExportSelection, ExportSnapshot, LogExportCancelled, export_destination,
    inspect_destination, save_debug_log,
)
from source.gui.debug_log_preferences import RETAINED_ROW_CHOICES


def _buttons(dialog: QDialog, accept: str) -> QDialogButtonBox:
    box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    box.button(QDialogButtonBox.StandardButton.Ok).setText(accept)
    box.button(QDialogButtonBox.StandardButton.Cancel).setText("キャンセル")
    box.accepted.connect(dialog.accept)
    box.rejected.connect(dialog.reject)
    return box


class DebugLogSettingsDialog(QDialog):
    def __init__(self, parent, rows: int, capacity: int) -> None:
        super().__init__(parent)
        self.setWindowTitle("デバッグログの設定")
        self.rows_combo = QComboBox()
        for value in RETAINED_ROW_CHOICES:
            self.rows_combo.addItem(f"{value:,}行", value)
        self.rows_combo.setCurrentIndex(max(0, self.rows_combo.findData(rows)))
        layout = QFormLayout(self)
        dialog_spacing(layout)
        layout.addRow("保持行数", self.rows_combo)
        note = QLabel(f"本文は最大 {capacity / (1024 * 1024):g} MiB です。行数と容量の両方を適用します。\n"
                      "保持行数を減らすと、上限を超えた履歴は削除されます。")
        note.setTextFormat(Qt.TextFormat.PlainText)
        note.setWordWrap(True)
        typography(note, 13)
        layout.addRow(note)
        self.buttons = _buttons(self, "適用")
        layout.addRow(self.buttons)
        self.resize(450, self.sizeHint().height())


class DebugLogExportDialog(QDialog):
    def __init__(self, parent, choices: list[tuple[str, ExportSelection | None]]) -> None:
        super().__init__(parent)
        self.setWindowTitle("デバッグログを保存")
        self.scope_combo = QComboBox()
        for label, choice in choices:
            self.scope_combo.addItem(label, choice)
            self.scope_combo.model().item(self.scope_combo.count() - 1).setEnabled(choice is not None)
        self.format_combo = QComboBox()
        self.format_combo.addItem("テキスト（.txt）", ExportFormat.TEXT)
        self.format_combo.addItem("JSON Lines（.jsonl）", ExportFormat.JSON_LINES)
        layout = QFormLayout(self)
        dialog_spacing(layout)
        layout.addRow("保存対象", self.scope_combo)
        layout.addRow("形式", self.format_combo)
        note = QLabel("文字コードは UTF-8 です。保存開始時点で共有履歴に残っているログを保存します。\n"
                      "ログ本文にエンジンのパスなど、PC固有の情報が含まれる場合があります。")
        note.setTextFormat(Qt.TextFormat.PlainText)
        note.setWordWrap(True)
        typography(note, 13)
        layout.addRow(note)
        self.buttons = _buttons(self, "保存先へ…")
        layout.addRow(self.buttons)
        self.resize(520, self.sizeHint().height())


@dataclass(frozen=True, slots=True)
class _Request:
    destination: Path
    output_format: ExportFormat
    snapshot: ExportSnapshot


class DebugLogSaveWorker(QObject):
    approval_needed = Signal(object)
    completed = Signal(object, object)  # ExportResult or exception

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="debug-log-save")
        self._cancel = Event()
        self._request: _Request | None = None
        self._future: Future | None = None
        self._approved_target = None
        self._preflighting = False
        self._sealed = False
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self._poll)

    @property
    def busy(self) -> bool:
        return self._request is not None

    def submit(self, destination: Path, output_format: ExportFormat, snapshot: ExportSnapshot) -> bool:
        if self.busy or self._sealed:
            return False
        self._cancel.clear()
        self._request = _Request(destination, output_format, snapshot)
        self._preflighting = True
        self._future = self._pool.submit(inspect_destination, destination, self._cancel.is_set)
        self._timer.start()
        return True

    def approve(self, overwrite: bool) -> None:
        if self._request is not None and self._future is None and self._approved_target is not None:
            if overwrite and not self._cancel.is_set():
                self._write()
            else:
                self._finish(None, LogExportCancelled())

    def cancel(self) -> None:
        self._cancel.set()
        if self._request is not None and self._future is None:
            self._finish(None, LogExportCancelled())

    def seal(self) -> None:
        self._sealed = True
        self.cancel()

    def shutdown(self) -> None:
        self.seal()
        self._pool.shutdown(wait=False)

    def _write(self) -> None:
        request = self._request
        assert request is not None
        self._preflighting = False
        self._future = self._pool.submit(save_debug_log, request.snapshot, request.destination,
                                         request.output_format, self._approved_target, self._cancel.is_set)
        self._timer.start()

    def _poll(self) -> None:
        if self._future is None or not self._future.done():
            return
        future, self._future = self._future, None
        self._timer.stop()
        try:
            result = future.result()
        except Exception as error:
            self._finish(None, error)
            return
        if not self._preflighting:
            self._finish(result, None)
        elif self._cancel.is_set():
            self._finish(None, LogExportCancelled())
        elif result is None:
            self._write()
        else:
            self._approved_target = result
            self.approval_needed.emit(self._request.destination)

    def _finish(self, result, error) -> None:
        self._request = None
        self._approved_target = None
        self.completed.emit(result, error)


def export_file_dialog(parent, output_format: ExportFormat, directory: str) -> QFileDialog:
    dialog = QFileDialog(parent, "ログの保存先", directory)
    dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
    dialog.setFileMode(QFileDialog.FileMode.AnyFile)
    dialog.setOption(QFileDialog.Option.DontConfirmOverwrite)
    dialog.setDefaultSuffix(output_format.value)
    dialog.setNameFilter("テキスト (*.txt)" if output_format is ExportFormat.TEXT else "JSON Lines (*.jsonl)")
    dialog.selectFile(f"debug-log.{output_format.value}")
    return dialog


def overwrite_dialog(parent, path: Path) -> QMessageBox:
    box = QMessageBox(parent)
    box.setWindowTitle("ログの上書き確認")
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(f"次のファイルを上書きしますか？\n\n{path}")
    yes = box.addButton("上書きする", QMessageBox.ButtonRole.AcceptRole)
    no = box.addButton("キャンセル", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(no)
    box.setEscapeButton(no)
    box.overwrite_button = yes
    return box
