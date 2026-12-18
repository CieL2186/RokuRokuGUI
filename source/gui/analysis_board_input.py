"""Route board and hand selections to a detached study."""

from collections.abc import Callable

from source.core.move import Move
from source.core.position import Position
from source.core.rules import get_piece_side


class AnalysisBoardInput:
    def __init__(
        self, position: Callable[[], Position | None], apply: Callable[[Move], bool],
        draw_selection: Callable[[str | None, tuple[str, ...], str | None], None],
        show_promotion: Callable[[str | None], None],
        message: Callable[[str], None],
    ) -> None:
        self._position = position
        self._apply = apply
        self._draw_selection = draw_selection
        self._show_promotion = show_promotion
        self._message = message
        self.square: str | None = None
        self.hand_piece: str | None = None
        self._promotion: dict[bool, Move] = {}

    def clear(self) -> None:
        self.square = self.hand_piece = None
        self._promotion.clear()
        self._show_promotion(None)
        self._draw_selection(None, (), None)

    def select_hand(self, side: str, piece: str) -> None:
        position = self._position()
        if (position is None or self._promotion or side != position.side_to_move
                or position.get_hand_count(side, piece) == 0):
            return
        if self.hand_piece == piece:
            self.clear()
            return
        self.square, self.hand_piece = None, piece
        self._draw_selection(None, tuple(position.get_legal_drop_squares(piece)), piece)

    def cancel_hand(self, side: str) -> None:
        position = self._position()
        if position is not None and side == position.side_to_move and self.hand_piece is not None:
            self.clear()

    def click_square(self, square: str) -> None:
        position = self._position()
        if position is None:
            return
        if self._promotion:
            self._promotion.clear()
            self._show_promotion(None)
        piece = position.get_piece_at(square)
        if square == self.square:
            self.clear()
        elif position.phase == "対局" and piece is not None and get_piece_side(piece) == position.side_to_move:
            self.square, self.hand_piece = square, None
            targets = tuple(dict.fromkeys(move.to_square for move in position.get_legal_moves_from(square)))
            self._draw_selection(square, targets, None)
        elif self.hand_piece is not None:
            self._submit(Move(None, square, drop_piece=self.hand_piece))
        elif self.square is not None:
            choices = [move for move in position.get_legal_moves_from(self.square) if move.to_square == square]
            if len(choices) == 2:
                self._promotion = {move.promote: move for move in choices}
                self._show_promotion(square)
            elif choices:
                self._submit(choices[0])
            else:
                self._message("そのマスには移動できません。")
        elif position.phase == "配置":
            self._message("駒台から配置する駒を選んでください。")

    def choose_promotion(self, promote: bool) -> None:
        if self._position() is not None and (move := self._promotion.get(promote)) is not None:
            self._submit(move)

    def _submit(self, move: Move) -> None:
        if self._apply(move):
            self.clear()
        else:
            self._message("その着手はこの検討局面では合法ではありません。")
