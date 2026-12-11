"""The original pixmaps shared by a board and both hand stands."""

from pathlib import Path

from PySide6.QtCore import QRectF
from PySide6.QtGui import QPainter, QPixmap


_ASSETS = Path(__file__).resolve().parents[1] / "assets"
_PIECE_NAMES = {
    "K": "king", "G": "gold", "S": "silver", "N": "knight", "L": "lance", "R": "rook",
    "B": "bishop", "P": "pawn", "+S": "prom_silver", "+N": "prom_knight", "+L": "prom_lance",
    "+P": "prom_pawn", "+R": "dragon", "+B": "horse",
}


class BoardImages:
    def __init__(self) -> None:
        self._pixmaps: dict[str, QPixmap] = {}

    def get(self, path: str) -> QPixmap:
        if path not in self._pixmaps:
            self._pixmaps[path] = QPixmap(str(_ASSETS / path))
        return self._pixmaps[path]

    def piece(self, side: str, piece: str) -> QPixmap:
        name = "king2" if side == "black" and piece == "K" else _PIECE_NAMES.get(piece)
        if name is None:
            name = _PIECE_NAMES.get(piece.removeprefix("+"), "pawn")
        return self.get(f"pieces/{side}_{name}.png")

    @property
    def image_count(self) -> int:
        return len(self._pixmaps)


def draw_pixmap(painter: QPainter, rect: QRectF, pixmap: QPixmap, *, flipped: bool = False) -> None:
    if flipped:
        painter.save()
        painter.translate(rect.center())
        painter.rotate(180)
        painter.translate(-rect.center())
    painter.drawPixmap(rect, pixmap, QRectF(pixmap.rect()))
    if flipped:
        painter.restore()
