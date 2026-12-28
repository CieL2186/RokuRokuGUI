"""File choices, confirmations and local preferences for manual KI2 operations."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
import re

from PySide6.QtCore import QSettings, QStandardPaths, Qt
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from source.gui.ui_style import dialog_spacing, readout
from source.kifu.ki2_writer import Ki2OutputFormat, PlacementOutputFormat, SaveFormat


_FORMAT_FILTERS = {
    Ki2OutputFormat.ENRICHED: "追加情報付きKI2 (*.ki2 *.KI2)",
    Ki2OutputFormat.BASIC: "基本KI2 (*.ki2 *.KI2)",
    PlacementOutputFormat.JSON: "配置棋譜 (*.rrkifu *.RRKIFU)",
}
_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True, slots=True)
class SaveChoice:
    path: str
    format: SaveFormat


def save_destination(raw_path: str, mode: SaveFormat = Ki2OutputFormat.ENRICHED) -> Path:
    path = Path(raw_path)
    name = path.name
    if (not name or raw_path.endswith(("/", "\\")) or name.endswith((".", " "))
            or name.casefold() == mode.suffix or _INVALID_NAME.search(name)
            or PureWindowsPath(name).is_reserved()):
        raise ValueError("Windowsで使用できるファイル名を指定してください。")
    if path.suffix and path.suffix.casefold() != mode.suffix:
        raise ValueError(f"拡張子は {mode.suffix} を指定してください。")
    if not path.suffix:
        path = path.with_name(name + mode.suffix)
    if len(path.name.encode("utf-16-le")) > 510:
        raise ValueError("ファイル名が長すぎます。")
    return path.absolute()


def filename_part(value: str, fallback: str, max_units: int) -> str:
    clean = _INVALID_NAME.sub("_", value)
    clean = re.sub(r"[\x7f-\x9f]", "_", clean).strip(" .")
    clean = clean.encode("utf-16-le", errors="ignore")[:max_units * 2].decode("utf-16-le", errors="ignore")
    return clean.rstrip(" .") or fallback


def suggested_filename(
    started_at: datetime | None, *names: str | None, source: Path | None = None, suffix: str = ".ki2",
) -> str:
    if source is not None:
        stem, ending = source.stem, "-copy"
    else:
        stamp = (started_at or datetime.now()).strftime("%Y%m%d-%H%M%S")
        stem = "_".join((f"66棋譜_{stamp}", *(name for name in names if isinstance(name, str) and name)))
        ending = ""
    stem = filename_part(stem, "66棋譜", 90)
    if PureWindowsPath(stem + ending).is_reserved():
        stem = "_" + stem
    return stem + ending + suffix


class KifuDialogs:
    def __init__(self, parent: QWidget, settings: QSettings | None = None) -> None:
        self.parent = parent
        self.settings = settings if settings is not None else QSettings("RokuRokuGUI", "RokuRokuGUI")

    def directory(self, operation: str) -> Path:
        stored = self.settings.value(f"kifu/{operation}Directory", "", type=str)
        documents = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        for candidate in (stored, documents):
            if candidate and Path(candidate).is_dir():
                return Path(candidate)
        return Path.home()

    def remember(self, operation: str, path: Path) -> None:
        self.settings.setValue(f"kifu/{operation}Directory", str(path.parent))

    def _file_dialog(self, title: str, directory: Path) -> QFileDialog:
        dialog = QFileDialog(self.parent)
        # Keep the Qt event loop running for a live match's timers and engine signals.
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog)
        dialog.setWindowTitle(title)
        dialog.setDirectory(str(directory))
        return dialog

    def choose_open(self) -> Path | None:
        dialog = self._file_dialog("棋譜を開く", self.directory("open"))
        dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
        dialog.setNameFilters(["棋譜 (*.ki2 *.KI2 *.rrkifu *.RRKIFU)",
                               "KI2棋譜 (*.ki2 *.KI2)", _FORMAT_FILTERS[PlacementOutputFormat.JSON]])
        try:
            return Path(dialog.selectedFiles()[0]).absolute() if dialog.exec() else None
        finally:
            dialog.deleteLater()

    def choose_directory(self, title: str, initial: Path | None = None) -> Path | None:
        dialog = self._file_dialog(title, initial or Path.home())
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly)
        try:
            return Path(dialog.selectedFiles()[0]).absolute() if dialog.exec() else None
        finally:
            dialog.deleteLater()

    def choose_save(self, name: str, *, basic_only: bool = False, placement_only: bool = False) -> SaveChoice | None:
        dialog = self._file_dialog("棋譜を保存", self.directory("save"))
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setFileMode(QFileDialog.FileMode.AnyFile)
        dialog.setOption(QFileDialog.Option.DontConfirmOverwrite)
        dialog.setDefaultSuffix("")
        if placement_only:
            formats = (PlacementOutputFormat.JSON,)
        else:
            formats = (Ki2OutputFormat.BASIC,) if basic_only else tuple(Ki2OutputFormat)
        dialog.setNameFilters([_FORMAT_FILTERS[mode] for mode in formats])
        dialog.selectNameFilter(_FORMAT_FILTERS[formats[0]])
        dialog.selectFile(name)
        try:
            if not dialog.exec():
                return None
            mode = next(mode for mode in formats if _FORMAT_FILTERS[mode] == dialog.selectedNameFilter())
            return SaveChoice(dialog.selectedFiles()[0], mode)
        finally:
            dialog.deleteLater()

    def confirm(self, title: str, summary: str, action: str, *, detail: str = "") -> bool:
        dialog = QMessageBox(self.parent)
        dialog.setWindowTitle(title)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(summary)
        if detail:
            dialog.setDetailedText(detail)
        accept = dialog.addButton(action, QMessageBox.ButtonRole.AcceptRole)
        back = dialog.addButton("戻る", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(back)
        try:
            dialog.exec()
            return dialog.clickedButton() is accept
        finally:
            dialog.deleteLater()

    def choose_exit(self, detail: str = "棋譜を保存しています。終了方法を選んでください。") -> str:
        dialog = QMessageBox(self.parent)
        dialog.setWindowTitle("保存中の終了")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(detail)
        wait = dialog.addButton("保存を待って終了", QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton("保存を取り消して終了", QMessageBox.ButtonRole.DestructiveRole)
        back = dialog.addButton("戻る", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(back)
        try:
            dialog.exec()
            selected = dialog.clickedButton()
            return "wait" if selected is wait else "cancel" if selected is cancel else "back"
        finally:
            dialog.deleteLater()

    def show_details(self, title: str, detail: str) -> None:
        dialog = QDialog(self.parent)
        dialog.setWindowTitle(title)
        dialog.resize(540, 320)
        layout = QVBoxLayout(dialog)
        dialog_spacing(layout)
        text = QPlainTextEdit()
        readout(text)
        text.setPlainText(detail)
        layout.addWidget(text)
        close = QPushButton("閉じる")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.finished.connect(dialog.deleteLater)
        dialog.show()
