"""Match-owned search display state and committed evaluations."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING

from source.core.move import Move
from source.engine.search_info import CentipawnScore, MateScore, SearchContext, SearchMailbox, SearchUpdate
from source.engine.usi_parser import RawSearchScore, WinDrawLoss

if TYPE_CHECKING:
    from source.controller.match_controller import SearchRequest


MAX_EVALUATION_POINTS = 2048


class SearchStatus(Enum):
    SEARCHING = "searching"
    STOPPING = "stopping"
    CANCELLED = "cancelled"
    MOVE_PENDING = "move_pending"
    MOVE_PAUSED = "move_paused"
    COMPLETED = "completed"
    ENDED = "ended"


@dataclass(frozen=True, slots=True)
class MatchSearchResult:
    update: SearchUpdate
    status: SearchStatus


@dataclass(frozen=True, slots=True)
class SeatSearchInfo:
    current: MatchSearchResult | None
    previous: MatchSearchResult | None


@dataclass(frozen=True, slots=True)
class MatchSearchSnapshot:
    match_id: int
    black: SeatSearchInfo
    white: SeatSearchInfo
    end_reason: str | None


@dataclass(frozen=True, slots=True)
class EvaluationPoint:
    context: SearchContext
    move: Move
    raw_score: RawSearchScore
    black_score: CentipawnScore | MateScore
    depth: int | None
    seldepth: int | None

    @property
    def ply(self) -> int:
        return self.context.target_ply


@dataclass(frozen=True, slots=True)
class EvaluationHistory:
    match_id: int
    points: tuple[EvaluationPoint, ...]
    evicted_through_ply: int


@dataclass(frozen=True, slots=True)
class WinRatePoint:
    context: SearchContext
    move: Move
    wdl: WinDrawLoss
    depth: int | None

    @property
    def ply(self) -> int:
        return self.context.confirmed_plies

    def follows(self, previous: WinRatePoint) -> bool:
        return (
            self.ply == previous.ply + 2 and self.context.engine == previous.context.engine
            and self.context.position.side_to_move == previous.context.position.side_to_move
            and (self.wdl.version, self.wdl.model_id, self.wdl.phase)
            == (previous.wdl.version, previous.wdl.model_id, previous.wdl.phase)
            and self.wdl.experimental == previous.wdl.experimental
            and not self.wdl.is_decisive
        )


@dataclass(frozen=True, slots=True)
class WinRateHistory:
    points: tuple[WinRatePoint, ...]
    evicted_through_ply: int | None


class MatchSearchInfo:
    def __init__(self) -> None:
        self._match_id = 0
        self._mailbox: SearchMailbox | None = None
        self._frozen: MatchSearchResult | None = None
        self._previous: dict[str, MatchSearchResult] = {}
        self._points: deque[EvaluationPoint] = deque(maxlen=MAX_EVALUATION_POINTS)
        self._evicted_through_ply = 0
        self._win_rates: deque[WinRatePoint] = deque(maxlen=MAX_EVALUATION_POINTS)
        self._win_rate_evicted_through: int | None = None
        self._end_reason: str | None = None

    def _clear_searches(self, match_id: int) -> None:
        if self._mailbox is not None:
            self._mailbox.close()
            self._mailbox = None
        self._match_id = match_id
        self._frozen = None
        self._previous.clear()
        self._end_reason = None

    def reset(self, match_id: int) -> None:
        self._clear_searches(match_id)
        self._points.clear()
        self._evicted_through_ply = 0
        self._win_rates.clear()
        self._win_rate_evicted_through = None

    def undo(self, match_id: int, confirmed_plies: int) -> None:
        self._clear_searches(match_id)
        while self._points and self._points[-1].ply > confirmed_plies:
            self._points.pop()
        self._evicted_through_ply = min(self._evicted_through_ply, confirmed_plies)
        while self._win_rates and self._win_rates[-1].ply >= confirmed_plies:
            self._win_rates.pop()
        if self._win_rate_evicted_through is not None:
            self._win_rate_evicted_through = min(self._win_rate_evicted_through, confirmed_plies - 1)
            if self._win_rate_evicted_through < 0:
                self._win_rate_evicted_through = None

    def begin(self, context: SearchContext) -> SearchMailbox:
        if self._mailbox is not None:
            self._mailbox.close()
        self._frozen = None
        self._mailbox = SearchMailbox(context)
        return self._mailbox

    def freeze(self, status: SearchStatus) -> None:
        if self._mailbox is not None:
            self._frozen = MatchSearchResult(self._mailbox.close(), status)
            self._mailbox = None
        elif self._frozen is not None:
            self._frozen = replace(self._frozen, status=status)

    def end(self, reason: str) -> None:
        self.freeze(SearchStatus.ENDED)
        self._end_reason = reason

    def commit(self, request: SearchRequest, move: Move, confirmed_plies: int) -> None:
        self.freeze(SearchStatus.COMPLETED)
        result, self._frozen = self._frozen, None
        if result is None or result.update.reply is None or result.update.reply.move != move:
            return
        context = result.update.snapshot.context
        if ((context.match_id, context.search_id, context.position.side_to_move)
                != (request.match_id, request.search_id, request.side)
                or context.target_ply != confirmed_plies):
            return
        self._previous[request.side] = result
        primary = next((row for row in result.update.snapshot.candidates if row.rank == 1), None)
        wdl = primary.latest_wdl if primary is not None else None
        if wdl is not None and wdl.black_wdl is not None and wdl.info.pv and wdl.info.pv[0] == move.to_usi():
            if len(self._win_rates) == MAX_EVALUATION_POINTS:
                self._win_rate_evicted_through = self._win_rates[0].ply
            self._win_rates.append(WinRatePoint(context, move, wdl.black_wdl, wdl.info.progress.depth))
        score = primary.latest_score if primary is not None else None
        if score is None or score.black_score is None or score.info.score is None:
            return
        # A score on a row naming a different move cannot describe this choice.
        if score.info.pv and score.info.pv[0] != move.to_usi():
            return
        if len(self._points) == MAX_EVALUATION_POINTS:
            self._evicted_through_ply = self._points[0].ply
        self._points.append(EvaluationPoint(
            context, move, score.info.score, score.black_score,
            score.info.progress.depth, score.info.progress.seldepth,
        ))

    def snapshot(self) -> MatchSearchSnapshot:
        current = self._frozen
        if self._mailbox is not None:
            current = MatchSearchResult(self._mailbox.read(), SearchStatus.SEARCHING)
        side = current.update.snapshot.context.position.side_to_move if current is not None else None
        return MatchSearchSnapshot(
            self._match_id,
            SeatSearchInfo(current if side == "black" else None, self._previous.get("black")),
            SeatSearchInfo(current if side == "white" else None, self._previous.get("white")),
            self._end_reason,
        )

    def history(self) -> EvaluationHistory:
        return EvaluationHistory(self._match_id, tuple(self._points), self._evicted_through_ply)

    def win_rate_history(self) -> WinRateHistory:
        return WinRateHistory(tuple(self._win_rates), self._win_rate_evicted_through)
