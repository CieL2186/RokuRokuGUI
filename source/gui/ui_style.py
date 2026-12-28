"""棋譜・研究パネル・ダイアログの共通表示。寸法は論理px。"""

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFontDatabase, QPainter, QTextOption
from PySide6.QtWidgets import QLabel, QStyledItemDelegate, QTableView, QWidget


def typography(widget: QWidget, size: int = 14, *, bold: bool = False) -> None:
    font = widget.font()
    font.setPixelSize(size)
    font.setBold(bold)
    widget.setFont(font)


def dialog_spacing(layout) -> None:
    layout.setContentsMargins(12, 12, 12, 12)
    layout.setSpacing(8)


def readout(editor, *, log: bool = False) -> None:
    editor.setReadOnly(True)
    if log:
        editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
    typography(editor, 14 if log else 13)
    editor.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    editor.setTabChangesFocus(True)


class ElidedLabel(QLabel):
    """レイアウトの幅を広げず、元の文字列を読み上げとツールチップに残す。"""

    def paintEvent(self, event) -> None:
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        painter = QPainter(self)
        self.style().drawItemText(painter, rect, self.alignment(), self.palette(), self.isEnabled(),
                                  text, self.foregroundRole())


class RowDelegate(QStyledItemDelegate):
    """選択行は標準の選択色に加えて太字で識別する。"""

    def initStyleOption(self, option, index) -> None:
        super().initStyleOption(option, index)
        if index.model() and self.parent().selectionModel().isSelected(index):
            option.font.setBold(True)

    def sizeHint(self, option, index) -> QSize:
        size = super().sizeHint(option, index)
        size.setHeight(max(24, size.height() + 4))
        return size


def result_table(table: QTableView) -> None:
    table.setAlternatingRowColors(True)
    table.setItemDelegate(RowDelegate(table))
    typography(table, 13)
    typography(table.horizontalHeader(), 13, bold=True)
    table.verticalHeader().setDefaultSectionSize(max(26, table.fontMetrics().height() + 6))
    table.setShowGrid(False)
    table.setWordWrap(False)
