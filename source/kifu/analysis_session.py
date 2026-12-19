"""Detached analysis positions, backed by an immutable replay and one variation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from typing import TYPE_CHECKING

from source.core.move import Move
from source.core.position import Position
from source.core.rules import get_base_piece, get_piece_side, is_promoted
from source.engine.analysis_target import AnalysisTarget
from source.engine.search_info import SearchPosition
from source.engine.search_request import AnalysisPositionId
from source.engine.sfen import encode_sfen
from source.kifu.model import PLACEMENT_PLIES, GameRecord, PlacementOnlyRecord
from source.kifu.replay import ReplayCancelled, ReplayFrame, ReplaySession, ReplaySource

if TYPE_CHECKING:
    from source.kifu.pv import PVReplay


_SESSIONS = count(1)


def replay_search_position(replay: ReplaySession) -> SearchPosition:
    frame = replay.frame
    hands = frame.hands_for_display()
    return SearchPosition(tuple(frame.board_for_display().items()), tuple(hands["black"].items()),
                          tuple(hands["white"].items()), frame.side_to_move, replay.phase, replay.last_move)


@dataclass(frozen=True, slots=True)
class AnalysisPosition:
    identity: AnalysisPositionId
    record_ply: int
    variation_ply: int
    confirmed_plies: int | None
    phase_ply: int
    position: SearchPosition
    has_legal_moves: bool


@dataclass(frozen=True, slots=True)
class AnalysisAvailability:
    verified_position: AnalysisTarget | None
    reason: str | None = None

    @property
    def target(self) -> AnalysisTarget | None:
        return self.verified_position if self.reason is None else None

    @property
    def position_command(self) -> str | None:
        return self.verified_position.position_command if self.verified_position is not None else None


def _is_completed_placement(position: Position) -> bool:
    """Recognize a legal placement endpoint without constructing an order for it."""
    if position.side_to_move != "black" or any(position.hands[side] for side in ("black", "white")):
        return False
    standard = Position(keep_undo=False)
    if any(position.board[square] != piece for square, piece in standard.board.items() if square[1] in "bcde"):
        return False
    for rank, side in (("a", "white"), ("f", "black")):
        pieces = tuple(position.board[file + rank] for file in "654321")
        if any(piece is None or is_promoted(piece) or get_piece_side(piece) != side for piece in pieces):
            return False
        kinds = {get_base_piece(piece) for piece in pieces}
        if kinds not in ({"K", "G", "S", "N", "L", "R"}, {"K", "G", "S", "N", "L", "B"}):
            return False
    return True


class AnalysisSession:
    """Owns a replay cursor and detached variation snapshots. It can run without Qt."""

    def __init__(self, replay: ReplaySession | None = None, *, on_change: Callable[[], None] | None = None) -> None:
        self._replay = ReplaySession(replay.prepared, replay.ply) if replay is not None else None
        self._on_change = on_change
        self._session_id = next(_SESSIONS)
        self._revision = 0
        self._variation: list[Move] = []
        self._variation_ply = 0
        record = self.record
        self._record_moves = (
            tuple(move.to_move() for move in record.placement.moves) if record and record.placement is not None else ()
        ) + (record.moves if isinstance(record, GameRecord) else ())
        self._record_tokens = tuple(move.to_usi() for move in self._record_moves)

        self._verified_position = Position(keep_undo=False)
        self._origin_command: str | None = "position startpos"
        self._origin_plies: int | None = 0
        if isinstance(record, GameRecord) and record.placement is None:
            self._verified_position = record.initial_position.to_position(keep_undo=False)
            if _is_completed_placement(self._verified_position):
                self._origin_plies = PLACEMENT_PLIES
                self._origin_command = "position sfen " + encode_sfen(self._verified_position, PLACEMENT_PLIES + 1)
            else:
                self._origin_plies = self._origin_command = None

        self._verified_ply = -1
        self._verification_error: tuple[int, str] | None = None
        self._frames = [self._anchor_snapshot()]
        self._current = self._make_current()
        self._availability: AnalysisAvailability | None = None

    @property
    def source(self) -> ReplaySource | None:
        return self._replay.prepared.source if self._replay is not None else None

    @property
    def record(self) -> GameRecord | PlacementOnlyRecord | None:
        return self._replay.prepared.record if self._replay is not None else None

    @property
    def record_ply(self) -> int:
        return self._replay.ply if self._replay is not None else 0

    @property
    def record_plies(self) -> int:
        return self._replay.total_plies if self._replay is not None else 0

    @property
    def record_history(self) -> tuple[Move, ...]:
        return self._record_moves[:self.record_ply]

    @property
    def variation(self) -> tuple[Move, ...]:
        return tuple(self._variation)

    @property
    def current(self) -> AnalysisPosition:
        return self._current

    def variation_position_at(self, ply: int) -> SearchPosition:
        if type(ply) is not int or not 0 <= ply <= len(self._variation):
            raise ValueError("仮手順の手数が範囲外です。")
        return self._frames[ply]

    def select_record_ply(self, ply: int) -> bool:
        if type(ply) is not int:
            return False
        if ply == self.record_ply:
            return self.return_to_origin()
        if self._replay is None or not self._replay.seek(ply):
            return False
        self._variation.clear()
        self._variation_ply = 0
        self._frames = [self._anchor_snapshot()]
        self._update_current()
        return True

    def seek_variation(self, ply: int) -> bool:
        if type(ply) is not int or not 0 <= ply <= len(self._variation) or ply == self._variation_ply:
            return False
        self._variation_ply = ply
        self._update_current()
        return True

    def step_variation(self, delta: int) -> bool:
        return type(delta) is int and self.seek_variation(self._variation_ply + delta)

    def return_to_origin(self) -> bool:
        return self.seek_variation(0)

    def apply_move(self, move: Move) -> bool:
        if (type(move) is not Move or type(move.to_square) is not str or type(move.promote) is not bool
                or (move.from_square is not None and type(move.from_square) is not str)
                or (move.drop_piece is not None and type(move.drop_piece) is not str)):
            return False
        if self._variation_ply < len(self._variation) and self._variation[self._variation_ply] == move:
            return self.step_variation(1)
        position = self.current.position.to_position()
        if not position.do_move(move):
            return False
        self._replace_suffix((move,), (SearchPosition.capture(position),))
        return True

    def import_pv(self, replay: PVReplay, ply: int) -> bool:
        """Apply the selected legal prefix atomically to its original analysis position."""
        if (type(ply) is not int or not 1 <= ply <= len(replay.steps)
                or replay.context.analysis_position_id != self.current.identity
                or replay.context.position != self.current.position):
            return False
        position = self.current.position.to_position()
        moves, frames = [], []
        for step in replay.steps[:ply]:
            if not position.do_move(step.move):
                return False
            frame = SearchPosition.capture(position)
            if frame != step.position:
                return False
            moves.append(step.move)
            frames.append(frame)
        self._replace_suffix(moves, frames)
        return True

    def availability(self, *, cancelled: Callable[[], bool] | None = None) -> AnalysisAvailability:
        if cancelled is not None and cancelled():
            raise ReplayCancelled
        if self._availability is None:
            self._availability = self._build_target(cancelled=cancelled)
        return self._availability

    def _anchor_snapshot(self) -> SearchPosition:
        if self._replay is None:
            return SearchPosition.capture(Position(keep_undo=False))
        return replay_search_position(self._replay)

    def _make_current(self) -> AnalysisPosition:
        position = self._frames[self._variation_ply]
        visible_plies = self.record_ply + self._variation_ply
        confirmed = None if self._origin_plies is None else self._origin_plies + visible_plies
        phase_ply = visible_plies
        if position.phase == "対局" and confirmed is not None:
            phase_ply = confirmed - PLACEMENT_PLIES
        return AnalysisPosition(AnalysisPositionId(self._session_id, self._revision), self.record_ply,
                                self._variation_ply, confirmed, phase_ply, position,
                                position.to_position().has_any_legal_moves())

    def _replace_suffix(
        self, moves: tuple[Move, ...] | list[Move], frames: tuple[SearchPosition, ...] | list[SearchPosition],
    ) -> None:
        self._variation[self._variation_ply:] = moves
        self._frames[self._variation_ply + 1:] = frames
        self._variation_ply += len(moves)
        self._update_current()

    def _update_current(self) -> None:
        self._revision += 1
        self._current = self._make_current()
        self._availability = None
        if self._on_change is not None:
            self._on_change()

    def _verify_record_prefix(self, ply: int, *, cancelled: Callable[[], bool] | None) -> str | None:
        if self._replay is None:
            return None
        if self._verification_error is not None and ply >= self._verification_error[0]:
            return self._verification_error[1]

        # The source and its frames are immutable. Reuse the verified prefix when seeking back.
        assert self._origin_plies is not None
        frames = self._replay.prepared.frames
        position = self._verified_position
        for index in range(self._verified_ply + 1, ply + 1):
            if cancelled is not None and cancelled():
                raise ReplayCancelled
            phase = "配置" if self._origin_plies + index < PLACEMENT_PLIES else "対局"
            if index and (index > len(self._record_moves) or not position.do_move(self._record_moves[index - 1])):
                detail = f"元棋譜の{index}手目を合法に再現できません。"
            elif position.phase != phase or ReplayFrame.from_position(position) != frames[index]:
                detail = f"元棋譜の{index}手局面が着手履歴と一致しません。"
            else:
                self._verified_ply = index
                continue
            self._verification_error = (index, detail)
            return detail
        return None

    def _build_target(self, *, cancelled: Callable[[], bool] | None) -> AnalysisAvailability:
        view = self.current
        if self._origin_command is None:
            return AnalysisAvailability(None, "配置完了時の盤面・持駒・手番を確認できず、USIの開始手数を確定できません。")
        if detail := self._verify_record_prefix(view.record_ply, cancelled=cancelled):
            return AnalysisAvailability(None, detail)

        anchor = self._frames[0]
        restored = anchor.to_position()
        for index, move in enumerate(self._variation[:view.variation_ply], 1):
            if not restored.do_move(move):
                return AnalysisAvailability(None, f"仮手順の{index}手目を合法に再現できません。")
        check = SearchPosition.capture(restored) if view.variation_ply else anchor
        if check != view.position:
            return AnalysisAvailability(None, "仮手順を再現した局面が表示局面と一致しません。")

        tokens = self._record_tokens[:view.record_ply] + tuple(move.to_usi() for move in restored.move_history)
        command = self._origin_command + (" moves " + " ".join(tokens) if tokens else "")
        assert view.confirmed_plies is not None
        target = AnalysisTarget(command, view.position, view.confirmed_plies, view.phase_ply + 1, view.identity)
        reason = None if view.has_legal_moves else "この局面には合法手がありません。"
        return AnalysisAvailability(target, reason)
