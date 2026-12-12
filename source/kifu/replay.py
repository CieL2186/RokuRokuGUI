"""Prepare immutable positions for viewing a complete battle record."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from source.core.impasse import score_impasse
from source.core.move import Move
from source.core.position import Position
from source.kifu.ki2_reader import Ki2LoadResult
from source.kifu.live_record import CapturedGameRecord
from source.kifu.model import GameRecord, RecordOutcome
from source.kifu.notation import Ki2NotationError, format_move


ReplaySource = CapturedGameRecord | Ki2LoadResult
_SQUARES = tuple(Position.create_empty_board())
_HAND_KINDS = "PLNSGBR"


class ReplayPreparationError(ValueError):
    def __init__(self, ply: int, detail: str) -> None:
        self.ply = ply
        super().__init__(f"{ply}手目: {detail}")


class ReplayCancelled(Exception):
    """The caller cancelled preparation."""


@dataclass(frozen=True, slots=True)
class ReplayFrame:
    board: tuple[str | None, ...]
    black_hand: tuple[int, ...]
    white_hand: tuple[int, ...]
    side_to_move: str

    @classmethod
    def from_position(cls, position: Position) -> ReplayFrame:
        return cls(
            tuple(position.board[square] for square in _SQUARES),
            tuple(position.hands["black"].get(kind, 0) for kind in _HAND_KINDS),
            tuple(position.hands["white"].get(kind, 0) for kind in _HAND_KINDS),
            position.side_to_move,
        )

    def board_for_display(self) -> dict[str, str | None]:
        return dict(zip(_SQUARES, self.board, strict=True))

    def hands_for_display(self) -> dict[str, dict[str, int]]:
        return {
            side: {kind: count for kind, count in zip(_HAND_KINDS, counts, strict=True) if count}
            for side, counts in (("black", self.black_hand), ("white", self.white_hand))
        }


@dataclass(frozen=True, slots=True)
class PreparedReplay:
    source: ReplaySource
    frames: tuple[ReplayFrame, ...]
    move_labels: tuple[str, ...]

    @property
    def record(self) -> GameRecord:
        return self.source.record


def prepare_replay(
    source: ReplaySource, *, cancelled: Callable[[], bool] | None = None,
) -> PreparedReplay:
    """Replay the complete record, including live records beyond the KI2 file limit."""
    if cancelled is not None and cancelled():
        raise ReplayCancelled
    record = source.record
    try:
        position = record.initial_position.to_position(keep_undo=False)
    except ValueError as exc:
        raise ReplayPreparationError(0, str(exc)) from exc

    frames = [ReplayFrame.from_position(position)]
    labels = []
    previous_to = None
    for ply, move in enumerate(record.moves, 1):
        if cancelled is not None and cancelled():
            raise ReplayCancelled
        try:
            label = format_move(position, move, previous_to, show_nonpromotion=True)
        except Ki2NotationError as exc:
            raise ReplayPreparationError(ply, str(exc)) from exc
        if not position.do_move(move):
            raise ReplayPreparationError(ply, "着手を適用できません。")
        labels.append(label)
        frames.append(ReplayFrame.from_position(position))
        previous_to = move.to_square

    if cancelled is not None and cancelled():
        raise ReplayCancelled
    _verify_final_position(position, source)
    if cancelled is not None and cancelled():
        raise ReplayCancelled
    return PreparedReplay(source, tuple(frames), tuple(labels))


def _verify_final_position(position: Position, source: ReplaySource) -> None:
    facts = source.facts if isinstance(source, Ki2LoadResult) else None
    expected_key = facts.final_position_key if facts is not None else source.position_key
    if position.repetition_key() != expected_key:
        raise ReplayPreparationError(source.record.plies, "最終局面が取得元の記録と一致しません。")
    if facts is not None:
        # Compare the reader's board facts without changing the recorded outcome.
        winner = position.get_game_result()
        mate = RecordOutcome(winner) if winner is not None else None
        if (mate != facts.checkmate_winner
                or (mate is None and position.is_stalemate()) != facts.stalemate
                or (facts.impasse_points is not None and score_impasse(position) != facts.impasse_points)):
            raise ReplayPreparationError(source.record.plies, "最終局面の盤面情報が取得元と一致しません。")


@dataclass(slots=True, weakref_slot=True)
class ReplaySession:
    prepared: PreparedReplay
    _ply: int = 0

    def __post_init__(self) -> None:
        if type(self._ply) is not int or not 0 <= self._ply <= self.total_plies:
            raise ValueError("開始手数が閲覧用棋譜の範囲外です。")

    @property
    def ply(self) -> int:
        return self._ply

    @property
    def total_plies(self) -> int:
        return self.prepared.record.plies

    @property
    def promotion_ranks(self) -> int:
        return self.prepared.record.initial_position.promotion_ranks

    @property
    def frame(self) -> ReplayFrame:
        return self.prepared.frames[self._ply]

    @property
    def last_move(self) -> Move | None:
        return self.prepared.record.moves[self._ply - 1] if self._ply else None

    def seek(self, ply: int) -> bool:
        if type(ply) is not int or not 0 <= ply <= self.total_plies or ply == self._ply:
            return False
        self._ply = ply
        return True

    def step(self, delta: int) -> bool:
        return self.seek(self._ply + delta)

    def first(self) -> bool:
        return self.seek(0)

    def last(self) -> bool:
        return self.seek(self.total_plies)
