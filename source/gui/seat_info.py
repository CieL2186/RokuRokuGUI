"""The two seat displays occupy the free space beside the board."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPalette
from PySide6.QtWidgets import QToolTip, QWidget


def accent(palette: QPalette) -> QColor:
    return QColor("#78ddc8" if palette.window().color().lightness() < 128 else "#006c62")


class SeatInfo(QWidget):
    def __init__(self, side: str, parent: QWidget):
        super().__init__(parent)
        self.side = side
        self.title = "▲ 先手" if side == "black" else "△ 後手"
        self.active = False
        self.name = self.kind = self.clock = self.rule = self.engine = ""
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def set_info(self, name: str, kind: str, clock: str, rule: str, active: bool, engine: str = "") -> None:
        if (name, kind, clock, rule, active, engine) == (
            self.name, self.kind, self.clock, self.rule, self.active, self.engine
        ):
            return
        self.name, self.kind, self.clock, self.rule, self.active, self.engine = name, kind, clock, rule, active, engine
        title = f"{self.title} {kind}" + (" 手番" if active else "")
        fields = (title, name, engine if engine != name else "", f"{rule} {clock}".strip())
        details = "\n".join(filter(None, fields))
        self.setToolTip(details)
        self.setAccessibleName(details)
        self.update()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            QToolTip.showText(self.mapToGlobal(self.rect().bottomLeft()), self.toolTip(), self)
            event.accept()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        palette = self.palette()
        ink = palette.color(QPalette.ColorRole.WindowText)
        highlight = accent(palette)
        background = palette.color(QPalette.ColorRole.Base)
        if self.active:
            background = QColor("#233f40" if background.lightness() < 128 else "#dbf1ec")
        painter.fillRect(self.rect(), background)
        painter.setPen(highlight if self.active else palette.color(QPalette.ColorRole.Mid))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        if self.active:
            painter.fillRect(0, 0, 4, self.height(), highlight)
        if self.hasFocus():
            painter.setPen(ink)
            painter.drawRect(self.rect().adjusted(2, 2, -3, -3))

        narrow = self.width() < 155
        rect = self.rect().adjusted(7, 2, -6, -2)
        font = self.font()
        font.setPixelSize(13 if narrow else 15)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(highlight if self.active else ink)
        heading = f"{self.title} {self.kind}"
        if self.active and painter.fontMetrics().horizontalAdvance(heading + " 手番") <= rect.width():
            heading += " 手番"
        painter.drawText(rect, Qt.AlignTop | Qt.AlignLeft, heading)

        painter.setPen(ink)
        font.setBold(False)
        font.setPixelSize(13 if narrow else 14)
        painter.setFont(font)
        name = painter.fontMetrics().elidedText(self.name, Qt.ElideRight, rect.width())
        painter.drawText(rect, Qt.AlignVCenter | Qt.AlignLeft, name)

        font.setBold(True)
        font.setPixelSize(16 if narrow else 21)
        painter.setFont(font)
        width = painter.fontMetrics().horizontalAdvance(self.clock)
        if width > rect.width():
            font.setPixelSize(14)
            painter.setFont(font)
            width = painter.fontMetrics().horizontalAdvance(self.clock)
        painter.drawText(rect, Qt.AlignBottom | Qt.AlignRight, self.clock)
        font.setBold(False)
        font.setPixelSize(12 if narrow else 13)
        painter.setFont(font)
        rule = self.rule
        if painter.fontMetrics().horizontalAdvance(rule) > rect.width() - width - 4:
            rule = rule.replace("加算 +", "+").replace("秒読み ", "秒読 ")
        rule = painter.fontMetrics().elidedText(rule, Qt.ElideRight, max(0, rect.width() - width - 4))
        painter.drawText(rect, Qt.AlignBottom | Qt.AlignLeft, rule)
        painter.end()
