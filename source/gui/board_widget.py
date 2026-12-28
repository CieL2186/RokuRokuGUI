from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import QEvent, QLineF, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from source.core.move import Move
from source.gui import board_geometry as geometry
from source.gui.board_images import BoardImages, draw_pixmap


class BoardWidget(QWidget):
    """Draw board data and emit logical squares for pointer input."""

    square_clicked = Signal(str)
    cancel_requested = Signal()
    BOARD_SIZE = geometry.BOARD_SIZE

    def __init__(self, parent: QWidget | None = None, *, images: BoardImages | None = None) -> None:
        super().__init__(parent)
        self._board = self.create_empty_board()
        self._selected_square: str | None = None
        self._highlight_squares: set[str] = set()
        self._last_move: Move | None = None
        self._flipped = False
        self.input_enabled = True
        self._display_transform: geometry.DisplayTransform | None = None
        self._images = images if images is not None else BoardImages()
        self._board_pixmap = self._images.get("board/66board.png")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("盤面")
        self._cursor_square = "6f"
        self._keyboard_cursor = False

    def sizeHint(self) -> QSize:
        return QSize(geometry.BOARD_WIDTH, round(geometry.BOARD_HEIGHT))

    def set_display_transform(self, transform: geometry.DisplayTransform) -> None:
        if self._display_transform != transform:
            self._display_transform = transform
            self.update()

    def _transform(self) -> geometry.DisplayTransform:
        if self._display_transform is not None:
            return self._display_transform
        return geometry.fit_transform(QRectF(self.rect()), geometry.BOARD_WIDTH, geometry.BOARD_HEIGHT)

    def set_board(self, board: dict[str, str | None], *, debug: bool = False) -> None:
        self._board = board.copy()
        if debug:
            print("board pieces =", {k: v for k, v in self._board.items() if v is not None})
        self.update()

    def set_selected_square(self, square: str | None) -> None:
        if square != self._selected_square:
            self._selected_square = square
            self.update()

    def set_highlight_squares(self, squares: Iterable[str]) -> None:
        highlights = set(squares)
        if highlights != self._highlight_squares:
            self._highlight_squares = highlights
            self.update()

    def set_legal_target_squares(self, squares: Iterable[str]) -> None:
        self.set_highlight_squares(squares)

    def set_last_move(self, move: Move | None) -> None:
        if move != self._last_move:
            self._last_move = move
            self.update()

    @property
    def last_move(self) -> Move | None:
        return self._last_move

    @property
    def last_move_squares(self) -> tuple[str, ...]:
        if self._last_move is None:
            return ()
        if self._last_move.from_square is None:
            return (self._last_move.to_square,)
        return self._last_move.from_square, self._last_move.to_square

    def set_flipped(self, flipped: bool) -> None:
        if self._flipped != flipped:
            self._flipped = flipped
            self.update()

    def is_flipped(self) -> bool:
        return self._flipped

    def clear_selection(self) -> None:
        self.set_selected_square(None)
        self.set_highlight_squares(())

    def get_square_at_position(self, x: float, y: float) -> str | None:
        point = self._transform().to_base(x, y)
        return geometry.square_at(point, self._flipped) if point is not None else None

    def get_square_rect_f(self, square: str) -> QRectF | None:
        rect = geometry.square_rect(square, self._flipped)
        transform = self._transform()
        return transform.map_rect(rect) if rect is not None and transform.scale > 0 else None

    def get_square_rect(self, square: str) -> QRect | None:
        rect = self.get_square_rect_f(square)
        return rect.toRect() if rect is not None else None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self.input_enabled:
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            point = event.position()
            square = self.get_square_at_position(point.x(), point.y())
            if square is not None:
                self._cursor_square = square
                self._keyboard_cursor = False
                self.update()
                self.square_clicked.emit(square)
        super().mousePressEvent(event)

    def event(self, event):
        if (event.type() == QEvent.ShortcutOverride and self.input_enabled
                and event.key() in (Qt.Key_Left, Qt.Key_Right)):
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        key = event.key()
        directions = {Qt.Key_Left: (-1, 0), Qt.Key_Right: (1, 0), Qt.Key_Up: (0, -1), Qt.Key_Down: (0, 1)}
        if not self.input_enabled:
            return super().keyPressEvent(event)
        if key in directions:
            dx, dy = directions[key]
            point = geometry.square_rect(self._cursor_square, self._flipped).center()
            point += QPointF(dx * geometry.CELL_WIDTH, dy * geometry.CELL_HEIGHT)
            self._cursor_square = geometry.square_at(point, self._flipped) or self._cursor_square
            self._keyboard_cursor = True
            self.setAccessibleDescription(self._cursor_square)
            self.update()
        elif key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            if not event.isAutoRepeat():
                self.square_clicked.emit(self._cursor_square)
        elif key == Qt.Key_Escape:
            self.cancel_requested.emit()
        else:
            return super().keyPressEvent(event)
        event.accept()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._keyboard_cursor = event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason)
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#f7f7f7"))
        transform = self._transform()
        if transform.scale > 0:
            painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing
                                   | QPainter.RenderHint.SmoothPixmapTransform)
            transform.apply(painter)
            self._draw_board(painter)
            self._draw_labels(painter)
            self._draw_selection(painter)
            self._draw_pieces(painter)
            self._draw_last_move(painter)
            if self.hasFocus() and self._keyboard_cursor and self.input_enabled:
                rect = geometry.square_rect(self._cursor_square, self._flipped)
                painter.setPen(QPen(QColor("#182e33"), 3, Qt.DashLine))
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(rect.adjusted(4, 4, -4, -4))
        painter.end()
        super().paintEvent(event)

    def _draw_board(self, painter: QPainter) -> None:
        visual = QRectF(0, 0, geometry.BOARD_WIDTH, geometry.BOARD_HEIGHT)
        if self._board_pixmap.isNull():
            painter.fillRect(visual, QColor("#e6c48c"))
        else:
            draw_pixmap(painter, visual, self._board_pixmap)

        top, left = geometry.LABEL_TOP, geometry.LABEL_LEFT
        right = left + geometry.GRID_WIDTH
        bottom = top + geometry.GRID_HEIGHT
        painter.setPen(QPen(QColor(40, 30, 20, 170), 1))
        for i in range(geometry.BOARD_SIZE + 1):
            y = top + i * geometry.CELL_HEIGHT
            x = left + i * geometry.CELL_WIDTH
            painter.drawLine(QLineF(left, y, right, y))
            painter.drawLine(QLineF(x, top, x, bottom))

    def _draw_labels(self, painter: QPainter) -> None:
        font = QFont()
        font.setPixelSize(15)
        painter.setFont(font)
        painter.setPen(QColor("#222222"))
        files, ranks = geometry.FILES, "一二三四五六"
        if self._flipped:
            files, ranks = files[::-1], ranks[::-1]
        for i, (file, rank) in enumerate(zip(files, ranks, strict=True)):
            x = geometry.LABEL_LEFT + i * geometry.CELL_WIDTH
            y = geometry.LABEL_TOP + i * geometry.CELL_HEIGHT
            painter.drawText(QRectF(x, 0, geometry.CELL_WIDTH, geometry.LABEL_TOP),
                             Qt.AlignmentFlag.AlignCenter, file)
            painter.drawText(QRectF(geometry.LABEL_LEFT + geometry.GRID_WIDTH, y,
                                    geometry.LABEL_RIGHT, geometry.CELL_HEIGHT), Qt.AlignmentFlag.AlignCenter, rank)

    def _draw_selection(self, painter: QPainter) -> None:
        for square in self._highlight_squares:
            rect = geometry.square_rect(square, self._flipped)
            if rect is not None:
                painter.fillRect(rect, QColor(100, 180, 255, 90))
                painter.setPen(QPen(QColor("#235c88"), 1.5))
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(rect.adjusted(2, 2, -2, -2))

        if self._selected_square is not None:
            rect = geometry.square_rect(self._selected_square, self._flipped)
            if rect is not None:
                painter.fillRect(rect, QColor(255, 220, 80, 120))
                painter.setPen(QPen(QColor("#d18f00"), 3))
                painter.drawRect(rect.adjusted(1.5, 1.5, -1.5, -1.5))

    def _draw_pieces(self, painter: QPainter) -> None:
        for square, piece in self._board.items():
            if piece is None:
                continue
            cell = geometry.square_rect(square, self._flipped)
            if cell is None:
                continue
            side, base, promoted = self._split_piece(piece)
            name = f"+{base}" if promoted else base
            pixmap = self._images.piece(side, name)
            rect = cell.adjusted(3, 3, -3, -3)
            if not pixmap.isNull():
                draw_pixmap(painter, rect, pixmap, flipped=self._flipped)
            else:
                self._draw_fallback_piece(painter, rect, side, name)

    def _draw_fallback_piece(self, painter: QPainter, rect: QRectF, side: str, name: str) -> None:
        painter.save()
        if self._flipped:
            painter.translate(rect.center())
            painter.rotate(180)
            painter.translate(-rect.center())
        font = QFont()
        font.setPixelSize(24)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#7a1f1f" if side == "white" else "#111111"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, name)
        painter.restore()

    def _draw_last_move(self, painter: QPainter) -> None:
        squares = self.last_move_squares
        for i, square in enumerate(squares):
            cell = geometry.square_rect(square, self._flipped)
            if cell is None:
                continue
            color = "#247447" if i == len(squares) - 1 else "#4b805e"
            painter.setPen(QPen(QColor(color), 2))
            # Inset corner marks remain distinct from selection fill and border.
            left, top, right, bottom = cell.adjusted(5, 5, -5, -5).getCoords()
            for x, y, dx, dy in ((left, top, 9, 9), (right, bottom, -9, -9)):
                painter.drawLine(QLineF(x, y, x + dx, y))
                painter.drawLine(QLineF(x, y, x, y + dy))

    @classmethod
    def create_empty_board(cls) -> dict[str, str | None]:
        return {file + rank: None for rank in geometry.RANKS for file in geometry.FILES}

    @staticmethod
    def _split_piece(piece: str) -> tuple[str, str, bool]:
        """Decode regular, promoted and side-prefixed piece codes."""
        text = piece.strip()
        promoted = text.startswith("+")
        text = text.removeprefix("+")
        if len(text) >= 2 and text[0] in {"b", "w"}:
            side = "black" if text[0] == "b" else "white"
            text = text[1:]
            promoted = promoted or text.startswith("+")
            text = text.removeprefix("+")
        else:
            side = "black" if text.isupper() else "white"
        return side, text.upper(), promoted
