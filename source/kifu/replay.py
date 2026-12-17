"""Prepare immutable positions for viewing recorded placements and battle moves."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from source.core.impasse import score_impasse
from source.core.move import Move
from source.core.position import Position
from source.core.rules import PROMOTION_ZONE_RANKS
from source.kifu.ki2_reader import Ki2LoadResult
from source.kifu.live_record import CapturedGameRecord, CapturedPlacementRecord
from source.kifu.model import GameRecord, InitialPosition, PlacementOnlyRecord, RecordOutcome
from source.kifu.notation import Ki2NotationError, format_move, format_placement
from source.kifu.placement_file import PlacementLoadResult


ReplaySource = CapturedGameRecord | CapturedPlacementRecord | Ki2LoadResult | PlacementLoadResult
_SQUARES = tuple(Position.create_empty_board())
_HAND_KINDS = "PLNSGBRK"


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
    def record(self) -> GameRecord | PlacementOnlyRecord:
        return self.source.record

    @property
    def placement_plies(self) -> int | None:
        placement = self.record.placement
        return placement.plies if placement is not None else None

    @property
    def total_plies(self) -> int:
        return len(self.frames) - 1


def prepare_replay(
    source: ReplaySource, *, cancelled: Callable[[], bool] | None = None,
) -> PreparedReplay:
    """Replay the complete record, including live records beyond the KI2 file limit."""
    if cancelled is not None and cancelled():
        raise ReplayCancelled
    record = source.record
    placement = record.placement
    try:
        position = (placement.to_position(plies=0) if placement is not None
                    else record.initial_position.to_position(keep_undo=False))
    except ValueError as exc:
        raise ReplayPreparationError(0, str(exc)) from exc

    frames = [ReplayFrame.from_position(position)]
    labels = []
    if placement is not None:
        for ply, move in enumerate(placement.moves, 1):
            if cancelled is not None and cancelled():
                raise ReplayCancelled
            if position.phase != "配置" or position.side_to_move != move.side or not position.do_move(move.to_move()):
                raise ReplayPreparationError(ply, "配置着手を適用できません。")
            labels.append(format_placement(move))
            frames.append(ReplayFrame.from_position(position))

        if isinstance(record, GameRecord):
            try:
                if position.phase != "対局" or record.initial_position != InitialPosition.from_state(
                    position.board, position.hands, position.side_to_move,
                ):
                    raise ValueError("配置完了局面と対局開始局面が一致しません。")
            except ValueError as exc:
                raise ReplayPreparationError(placement.plies, str(exc)) from exc

    previous_to = None
    battle_moves = record.moves if isinstance(record, GameRecord) else ()
    for ply, move in enumerate(battle_moves, len(frames)):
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
    _verify_final_position(position, source, len(frames) - 1)
    if cancelled is not None and cancelled():
        raise ReplayCancelled
    return PreparedReplay(source, tuple(frames), tuple(labels))


def _verify_final_position(position: Position, source: ReplaySource, ply: int) -> None:
    facts = source.facts if isinstance(source, Ki2LoadResult) else None
    expected_key = facts.final_position_key if facts is not None else source.position_key
    if position.repetition_key() != expected_key:
        raise ReplayPreparationError(ply, "最終局面が取得元の記録と一致しません。")
    if facts is not None:
        # Compare the reader's board facts without changing the recorded outcome.
        winner = position.get_game_result()
        mate = RecordOutcome(winner) if winner is not None else None
        if (mate != facts.checkmate_winner
                or (mate is None and position.is_stalemate()) != facts.stalemate
                or (facts.impasse_points is not None and score_impasse(position) != facts.impasse_points)):
            raise ReplayPreparationError(ply, "最終局面の盤面情報が取得元と一致しません。")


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
        return self.prepared.total_plies

    @property
    def phase(self) -> str:
        if isinstance(self.prepared.record, PlacementOnlyRecord):
            return "配置"
        return "配置" if self._ply < (self.prepared.placement_plies or 0) else "対局"

    @property
    def phase_ply(self) -> int:
        return self._ply if self.phase == "配置" else self._ply - (self.prepared.placement_plies or 0)

    @property
    def promotion_ranks(self) -> int:
        record = self.prepared.record
        return record.initial_position.promotion_ranks if isinstance(record, GameRecord) else PROMOTION_ZONE_RANKS

    @property
    def frame(self) -> ReplayFrame:
        return self.prepared.frames[self._ply]

    @property
    def last_move(self) -> Move | None:
        if not self._ply:
            return None
        record = self.prepared.record
        placement = record.placement
        if placement is not None and self._ply <= placement.plies:
            return placement.moves[self._ply - 1].to_move()
        return record.moves[self.phase_ply - 1]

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
