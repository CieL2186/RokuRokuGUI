"""Keep the board and both hand stands at a common scale."""

from math import ceil

from PySide6.QtCore import QRectF, QSize, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QSizePolicy, QWidget

from source.gui import board_geometry as geometry
from source.gui.board_images import BoardImages
from source.gui.board_widget import BoardWidget
from source.gui.hand_stand_widget import HandStandWidget
from source.gui.seat_info import SeatInfo


class BoardDisplayGroup(QWidget):
    geometry_changed = Signal()
    MIN_SCALE = 42 / geometry.CELL_WIDTH

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.images = BoardImages()
        self.board_widget = BoardWidget(self, images=self.images)
        self.black_hand_stand = HandStandWidget("black", self, images=self.images)
        self.white_hand_stand = HandStandWidget("white", self, images=self.images)
        self.seats = {side: SeatInfo(side, self) for side in ("black", "white")}
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._transform = geometry.DisplayTransform(0, 0, 0)
        self._reflow()

    @property
    def scale(self) -> float:
        return self._transform.scale

    def sizeHint(self) -> QSize:
        return QSize(geometry.GROUP_WIDTH, ceil(geometry.GROUP_HEIGHT))

    def minimumSizeHint(self) -> QSize:
        return QSize(ceil(geometry.GROUP_WIDTH * self.MIN_SCALE), ceil(geometry.GROUP_HEIGHT * self.MIN_SCALE))

    def set_hands(self, hands: dict[str, dict[str, int]]) -> None:
        self.black_hand_stand.set_hands(hands.get("black"))
        self.white_hand_stand.set_hands(hands.get("white"))

    def set_turn_side(self, side: str | None) -> None:
        self.black_hand_stand.set_active(side == "black")
        self.white_hand_stand.set_active(side == "white")

    def set_input_enabled(self, enabled: bool) -> None:
        for widget in (self.board_widget, self.black_hand_stand, self.white_hand_stand):
            widget.input_enabled = enabled

    def set_flipped(self, flipped: bool) -> None:
        if self.board_widget.is_flipped() == flipped:
            return
        self.board_widget.set_flipped(flipped)
        self.black_hand_stand.set_flipped(flipped)
        self.white_hand_stand.set_flipped(flipped)
        self._reflow()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._reflow()

    def _reflow(self) -> None:
        self._transform = geometry.fit_transform(QRectF(self.contentsRect()), geometry.GROUP_WIDTH, geometry.GROUP_HEIGHT)
        widgets = (self.board_widget, self.black_hand_stand, self.white_hand_stand)
        bases = geometry.group_rects(self.board_widget.is_flipped())
        for widget, base in zip(widgets, bases, strict=True):
            bounds, local = self._transform.child(base)
            widget.set_display_transform(local)
            widget.setGeometry(bounds)
        # The free strip above/below each stand follows its physical position.
        for stand, base in zip(widgets[1:], bases[1:], strict=True):
            seat = self.seats[stand.side]
            spare = round((geometry.GROUP_HEIGHT - geometry.STAND_HEIGHT) * self.scale)
            height = max(0, min(72, spare - 12))
            y = stand.geometry().bottom() + 7 if base.top() == 0 else stand.y() - height - 6
            seat.setGeometry(stand.x(), y, stand.width(), height)
        self.geometry_changed.emit()
