from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QWidget

from source.gui import board_geometry as geometry
from source.gui.board_images import BoardImages, draw_pixmap


@dataclass(frozen=True, slots=True)
class HandPieceLayout:
    slot: QRectF
    images: tuple[QRectF, ...]
    badge: QRectF | None
    count: int


class HandStandWidget(QWidget):
    """Draw each available hand-piece kind within its own slot."""

    hand_piece_clicked = Signal(str, str)  # side, piece
    hand_cancel_requested = Signal(str)  # side

    PIECE_ORDER = ("P", "L", "N", "S", "G", "B", "R", "K")
    _SLOT_GRID = {
        "P": (0, 0),
        "B": (0, 1), "R": (1, 1), "K": (3, 1),
        "L": (0, 2), "N": (1, 2), "S": (2, 2), "G": (3, 2),
    }
    _ROW_TOPS = (28, 115, 204)

    def __init__(self, side: str, parent: QWidget | None = None, *, images: BoardImages | None = None) -> None:
        super().__init__(parent)
        self.side = side
        self.hands: dict[str, int] = {}
        self.selected_piece: str | None = None
        self.active = False
        self.input_enabled = True
        self._flipped = False
        self._display_transform: geometry.DisplayTransform | None = None
        self._images = images if images is not None else BoardImages()
        self.stand_pixmap = self._images.get(f"stands/{side}_stands.png")
        if side == "black" and self.stand_pixmap.isNull():
            self.stand_pixmap = self._images.get("stands/brack_stands.png")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("先手の駒台" if side == "black" else "後手の駒台")
        self._cursor_piece: str | None = None

    def sizeHint(self) -> QSize:
        return QSize(geometry.STAND_WIDTH, geometry.STAND_HEIGHT)

    def set_display_transform(self, transform: geometry.DisplayTransform) -> None:
        if self._display_transform != transform:
            self._display_transform = transform
            self.update()

    def _transform(self) -> geometry.DisplayTransform:
        if self._display_transform is not None:
            return self._display_transform
        return geometry.fit_transform(QRectF(self.rect()), geometry.STAND_WIDTH, geometry.STAND_HEIGHT)

    def set_hands(self, hands: dict[str, int] | None) -> None:
        normalized = self._normalize_hands(hands or {})
        if normalized != self.hands:
            self.hands = normalized
            if self._cursor_piece not in self.hands:
                self._cursor_piece = None
            self.update()

    def set_selected_piece(self, piece: str | None) -> None:
        if self.selected_piece != piece:
            self.selected_piece = piece
            self.update()

    def set_active(self, active: bool) -> None:
        if self.active != active:
            self.active = active
            self.update()

    def set_flipped(self, flipped: bool) -> None:
        if self._flipped != flipped:
            self._flipped = flipped
            self.update()

    @classmethod
    def _slot(cls, piece: str) -> QRectF:
        col, row = cls._SLOT_GRID[piece]
        return QRectF(13 + 42 * col, cls._ROW_TOPS[row], 38, 68)

    def piece_layout(self, piece: str) -> HandPieceLayout | None:
        """Return current draw rectangles in the stand's base coordinates."""
        count = self.hands.get(piece, 0)
        if count <= 0 or piece not in self._SLOT_GRID:
            return None
        slot = self._slot(piece)
        x, y = slot.x(), slot.y()
        if count == 1:
            return HandPieceLayout(slot, (QRectF(x + 1, y + 1, 36, 42.48),), None, count)
        back = QRectF(x + 5, y + 2, 32, 37.76)
        front = QRectF(x + 1, y + 7, 32, 37.76)
        badge = QRectF(x + 14, y + 46, 24, 20)
        return HandPieceLayout(slot, (back, front), badge, count)

    def get_piece_at_position(self, x: float, y: float) -> str | None:
        point = self._transform().to_base(x, y)
        if point is None:
            return None
        px, py = round(point.x(), 10), round(point.y(), 10)
        for piece in self.PIECE_ORDER:
            if self.hands.get(piece, 0) <= 0:
                continue
            slot = self._slot(piece)
            if slot.left() <= px < slot.right() and slot.top() <= py < slot.bottom():
                return piece
        return None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self.input_enabled:
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.hand_cancel_requested.emit(self.side)
        elif event.button() == Qt.MouseButton.LeftButton and self.active:
            point = event.position()
            piece = self.get_piece_at_position(point.x(), point.y())
            if piece is None:
                self.hand_cancel_requested.emit(self.side)
            else:
                self._cursor_piece = piece
                self.hand_piece_clicked.emit(self.side, piece)
        else:
            super().mousePressEvent(event)

    def event(self, event):
        if (event.type() == QEvent.ShortcutOverride and self.input_enabled and self.active
                and event.key() in (Qt.Key_Left, Qt.Key_Right)):
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        if not self.input_enabled or not self.active:
            return super().keyPressEvent(event)
        pieces = [piece for piece in self.PIECE_ORDER if self.hands.get(piece)]
        key = event.key()
        if key == Qt.Key_Escape:
            self.hand_cancel_requested.emit(self.side)
        elif pieces and key in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
            step = -1 if key in (Qt.Key_Left, Qt.Key_Up) else 1
            index = pieces.index(self._cursor_piece) if self._cursor_piece in pieces else 0
            self._cursor_piece = pieces[(index + step) % len(pieces)]
            self.setAccessibleDescription(self._cursor_piece)
            self.update()
        elif pieces and key in (Qt.Key_Enter, Qt.Key_Return, Qt.Key_Space):
            if not event.isAutoRepeat():
                self.hand_piece_clicked.emit(self.side, self._cursor_piece or pieces[0])
        else:
            return super().keyPressEvent(event)
        event.accept()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if self._cursor_piece is None:
            self._cursor_piece = next((p for p in self.PIECE_ORDER if self.hands.get(p)), None)
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        transform = self._transform()
        if transform.scale <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHints(QPainter.RenderHint.SmoothPixmapTransform | QPainter.RenderHint.Antialiasing)
        transform.apply(painter)
        surface = QRectF(0, 0, geometry.STAND_WIDTH, geometry.STAND_HEIGHT)
        if self.stand_pixmap.isNull():
            painter.fillRect(surface, QColor(118, 72, 36))
        else:
            draw_pixmap(painter, surface, self.stand_pixmap)
        for piece in self.PIECE_ORDER:
            layout = self.piece_layout(piece)
            if layout is not None:
                self._draw_piece(painter, piece, layout)
        if not self.active:
            painter.fillRect(surface, QColor(255, 255, 255, 45))
        painter.end()

    def _draw_piece(self, painter: QPainter, piece: str, layout: HandPieceLayout) -> None:
        pixmap = self._images.piece(self.side, piece)
        for rect in layout.images:
            if pixmap.isNull():
                self._draw_fallback_piece(painter, rect, piece)
            else:
                draw_pixmap(painter, rect, pixmap, flipped=self._flipped)
        if layout.badge is not None:
            self._draw_count(painter, layout.badge, layout.count)
        if self.selected_piece == piece:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#ffbe28"), 2))
            painter.drawRoundedRect(layout.slot.adjusted(2, 2, -2, -2), 5, 5)
        if self.hasFocus() and self.active and self.input_enabled and self._cursor_piece == piece:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor("#182e33"), 3, Qt.DashLine))
            painter.drawRect(layout.slot.adjusted(3, 3, -3, -3))

    def _draw_fallback_piece(self, painter: QPainter, rect: QRectF, piece: str) -> None:
        painter.save()
        if self._flipped:
            painter.translate(rect.center())
            painter.rotate(180)
            painter.translate(-rect.center())
        painter.setBrush(QColor(245, 220, 150))
        painter.setPen(QPen(QColor(90, 55, 20), 1))
        painter.drawRoundedRect(rect, 4, 4)
        font = QFont()
        font.setPixelSize(14)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, piece)
        painter.restore()

    @staticmethod
    def _draw_count(painter: QPainter, rect: QRectF, count: int) -> None:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#4b3020"))
        painter.drawRoundedRect(rect, 4, 4)
        font = QFont()
        font.setPixelSize(16)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#fff5dc"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, str(count))

    def _normalize_hands(self, hands: dict[str, int]) -> dict[str, int]:
        normalized: dict[str, int] = {}

        for piece, count in hands.items():
            if count is None:
                continue

            try:
                count_int = int(count)
            except (TypeError, ValueError):
                continue

            if count_int <= 0:
                continue

            normalized[self._normalize_piece_name(str(piece))] = count_int

        return normalized

    def _normalize_piece_name(self, piece: str) -> str:
        piece = piece.strip()

        if piece in {
            "K", "G", "S", "N", "L", "R", "B", "P",
            "+S", "+N", "+L", "+P", "+R", "+B",
        }:
            return piece

        jp_map = {
            "玉": "K",
            "王": "K",
            "金": "G",
            "銀": "S",
            "桂": "N",
            "桂馬": "N",
            "香": "L",
            "香車": "L",
            "飛": "R",
            "飛車": "R",
            "角": "B",
            "角行": "B",
            "歩": "P",
            "歩兵": "P",
            "と": "+P",
            "成銀": "+S",
            "成桂": "+N",
            "成香": "+L",
            "龍": "+R",
            "竜": "+R",
            "馬": "+B",
        }
        return jp_map.get(piece, piece)
