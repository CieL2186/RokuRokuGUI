"""Logical coordinates for the board and its two hand stands."""

from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRect, QRectF
from PySide6.QtGui import QPainter


FILES = "654321"
RANKS = "abcdef"
BOARD_SIZE = len(FILES)
CELL_WIDTH = 64
CELL_HEIGHT = 67.2
LABEL_LEFT = 28
LABEL_TOP = 30
LABEL_RIGHT = 36
LABEL_BOTTOM = 28
GRID_WIDTH = BOARD_SIZE * CELL_WIDTH
GRID_HEIGHT = BOARD_SIZE * CELL_HEIGHT
BOARD_WIDTH = LABEL_LEFT + GRID_WIDTH + LABEL_RIGHT
BOARD_HEIGHT = LABEL_TOP + GRID_HEIGHT + LABEL_BOTTOM
STAND_WIDTH = 190
STAND_HEIGHT = 320
STAND_GAP = 10
GROUP_WIDTH = BOARD_WIDTH + 2 * (STAND_WIDTH + STAND_GAP)
GROUP_HEIGHT = BOARD_HEIGHT


@dataclass(frozen=True, slots=True)
class DisplayTransform:
    scale: float
    x: float
    y: float

    def map_rect(self, rect: QRectF) -> QRectF:
        return QRectF(self.x + rect.x() * self.scale, self.y + rect.y() * self.scale,
                      rect.width() * self.scale, rect.height() * self.scale)

    def to_base(self, x: float, y: float) -> QPointF | None:
        if self.scale == 0:
            return None
        return QPointF((x - self.x) / self.scale, (y - self.y) / self.scale)

    def apply(self, painter: QPainter) -> None:
        painter.translate(self.x, self.y)
        painter.scale(self.scale, self.scale)

    def child(self, rect: QRectF) -> tuple[QRect, "DisplayTransform"]:
        mapped = self.map_rect(rect)
        # Ignore floating-point noise at integer edges before rounding outwards.
        left, top, right, bottom = (round(edge, 9) for edge in mapped.getCoords())
        bounds = QRectF(left, top, right - left, bottom - top).toAlignedRect()
        return bounds, DisplayTransform(self.scale, mapped.x() - bounds.x(), mapped.y() - bounds.y())


def fit_transform(available: QRectF, base_width: float, base_height: float) -> DisplayTransform:
    scale = max(0.0, min(available.width() / base_width, available.height() / base_height))
    x = available.x() + (available.width() - base_width * scale) / 2
    y = available.y() + (available.height() - base_height * scale) / 2
    return DisplayTransform(scale, x, y)


def group_rects(flipped: bool) -> tuple[QRectF, QRectF, QRectF]:
    """Return the board, black stand and white stand in that order."""
    board = QRectF(STAND_WIDTH + STAND_GAP, 0, BOARD_WIDTH, BOARD_HEIGHT)
    far = QRectF(0, 0, STAND_WIDTH, STAND_HEIGHT)
    near = QRectF(board.right() + STAND_GAP, GROUP_HEIGHT - STAND_HEIGHT, STAND_WIDTH, STAND_HEIGHT)
    return (board, far, near) if flipped else (board, near, far)


def square_rect(square: str, flipped: bool) -> QRectF | None:
    if len(square) != 2 or square[0] not in FILES or square[1] not in RANKS:
        return None
    col, row = FILES.index(square[0]), RANKS.index(square[1])
    if flipped:
        col, row = BOARD_SIZE - 1 - col, BOARD_SIZE - 1 - row
    return QRectF(LABEL_LEFT + col * CELL_WIDTH, LABEL_TOP + row * CELL_HEIGHT, CELL_WIDTH, CELL_HEIGHT)


def square_at(point: QPointF, flipped: bool) -> str | None:
    # Stabilize exact transformed boundaries against floating point round-off.
    col = round((point.x() - LABEL_LEFT) / CELL_WIDTH, 12)
    row = round((point.y() - LABEL_TOP) / CELL_HEIGHT, 12)
    if not (0 <= col < BOARD_SIZE and 0 <= row < BOARD_SIZE):
        return None
    col, row = int(col), int(row)
    if flipped:
        col, row = BOARD_SIZE - 1 - col, BOARD_SIZE - 1 - row
    return FILES[col] + RANKS[row]
