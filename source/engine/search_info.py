"""Immutable snapshots of one USI search, shared by play and analysis."""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
import re
from threading import Lock

from source.core.move import Move
from source.core.position import Position
from source.engine.search_request import AnalysisPositionId
from source.engine.usi_parser import (
    MAX_SEARCH_CANDIDATES, MAX_SEARCH_INFO_BYTES, BestMoveResponse, RawSearchScore, ScoreBound, ScoreKind, SearchProgress,
    USIIdentity, USISearchInfo,
)


@dataclass(frozen=True, slots=True)
class SearchPosition:
    board: tuple[tuple[str, str | None], ...]
    black_hand: tuple[tuple[str, int], ...]
    white_hand: tuple[tuple[str, int], ...]
    side_to_move: str
    phase: str
    previous_move: Move | None

    @classmethod
    def capture(cls, position: Position) -> SearchPosition:
        return cls(
            tuple(position.board.items()),
            tuple(position.hands["black"].items()),
            tuple(position.hands["white"].items()),
            position.side_to_move,
            position.phase,
            position.move_history[-1] if position.move_history else None,
        )

    def to_position(self) -> Position:
        """Restore a detached position for legality checks and notation."""
        position = Position(keep_undo=False)
        position.board = dict(self.board)
        position.hands = {"black": dict(self.black_hand), "white": dict(self.white_hand)}
        position.phase = self.phase
        position.side_to_move = self.side_to_move
        return position


@dataclass(frozen=True, slots=True)
class SearchEngine:
    generation: int
    identity: USIIdentity
    executable_name: str | None = None


@dataclass(frozen=True, slots=True)
class SearchContext:
    search_id: int
    engine: SearchEngine
    position: SearchPosition
    confirmed_plies: int
    phase_ply: int | None = None
    series_id: int | None = None
    match_id: int | None = None
    turn_id: int | None = None
    revision: int | None = None
    undo_generation: int | None = None
    analysis_position_id: AnalysisPositionId | None = None

    @property
    def target_ply(self) -> int:
        return self.confirmed_plies + 1


@dataclass(frozen=True, slots=True)
class CentipawnScore:
    value: int
    bound: ScoreBound


@dataclass(frozen=True, slots=True)
class MateScore:
    winning_side: str | None
    plies: int | None
    bound: ScoreBound


_OPPOSITE_SIDE = {"black": "white", "white": "black"}
_REVERSED_BOUND = {
    ScoreBound.EXACT: ScoreBound.EXACT,
    ScoreBound.LOWER: ScoreBound.UPPER,
    ScoreBound.UPPER: ScoreBound.LOWER,
}


def normalize_score(score: RawSearchScore, side_to_move: str) -> CentipawnScore | MateScore | None:
    """Convert a root-side score to Black's perspective without rescaling it."""
    opposite = _OPPOSITE_SIDE[side_to_move]
    bound = score.bound if side_to_move == "black" else _REVERSED_BOUND[score.bound]
    token = score.token
    if token is None:
        return None
    if score.kind is ScoreKind.CP:
        value = int(token)
        return CentipawnScore(value if side_to_move == "black" else -value, bound)

    plies = None if token in ("+", "-") else abs(int(token))
    if token.startswith("-"):
        winning_side = opposite
    elif token.startswith("+") or plies:
        winning_side = side_to_move
    else:
        # An unsigned zero carries no mate direction.
        winning_side = None
    return MateScore(winning_side, plies, bound)


@dataclass(frozen=True, slots=True)
class SearchSample:
    sequence: int
    info: USISearchInfo
    black_score: CentipawnScore | MateScore | None


@dataclass(frozen=True, slots=True)
class RankedSearchResult:
    rank: int
    latest_score: SearchSample | None = None
    latest_pv: SearchSample | None = None
    latest_pair: SearchSample | None = None

    @property
    def display_sample(self) -> SearchSample | None:
        """Prefer a paired row. A partial row supplies only the fields it contains."""
        return self.latest_pair or self.latest_pv or self.latest_score


@dataclass(frozen=True, slots=True)
class SearchSnapshot:
    context: SearchContext
    progress: SearchProgress
    candidates: tuple[RankedSearchResult, ...]
    latest_progress_info: USISearchInfo | None = None


@dataclass(frozen=True, slots=True)
class SearchUpdate:
    snapshot: SearchSnapshot
    reply: BestMoveResponse | None = None


class SearchMailbox:
    """One overwriteable slot per search, closed by the owner of the match."""

    def __init__(self, context: SearchContext) -> None:
        self.context = context
        self._latest = SearchUpdate(SearchSnapshot(context, SearchProgress(), ()))
        self._closed = False
        self._lock = Lock()

    def publish(self, update: SearchUpdate) -> None:
        if update.snapshot.context is not self.context:
            return
        with self._lock:
            if not self._closed and self._latest.reply is None:
                previous = self._latest
                self._latest = update
            else:
                return
        # Release the replaced snapshot outside the lock.
        del previous

    def read(self) -> SearchUpdate:
        with self._lock:
            return self._latest

    def close(self) -> SearchUpdate:
        with self._lock:
            self._closed = True
            return self._latest


_SMALL_UINT = r"[0-9]{1,18}"
_PV_TOKEN = r"(?:[A-Z]\*[1-6][a-f]|[1-6][a-f][1-6][a-f]\+?|resign)"
_COMPLETE_INFO = re.compile(
    rf"depth {_SMALL_UINT}(?P<seldepth> seldepth {_SMALL_UINT})?"
    rf" score (?:cp [+-]?{_SMALL_UINT}|mate (?:[+-]?{_SMALL_UINT}|[+-]))"
    r"(?: lowerbound| upperbound)?(?: multipv (?P<rank>[1-9][0-9]?))?"
    rf" nodes {_SMALL_UINT}(?P<nps> nps {_SMALL_UINT})?(?P<hashfull> hashfull {_SMALL_UINT})?"
    rf"(?P<time> time {_SMALL_UINT})? pv {_PV_TOKEN}(?: {_PV_TOKEN})*"
)


class CompleteInfoBuffer:
    """Coalesce only complete rows with identical sets of progress fields.

    Every such row replaces score and PV together and updates the same fields.
    Unrecognized, partial and different-shape rows require an ordered drain.
    """

    def __init__(self) -> None:
        self._batch: dict[int, str] = {}
        self._shape: tuple[bool, ...] = ()

    def offer(self, text: str) -> bool:
        if len(text) > MAX_SEARCH_INFO_BYTES:
            return False
        match = _COMPLETE_INFO.fullmatch(text)
        if match is None:
            return False
        rank = int(match["rank"]) if match["rank"] is not None else 1
        if rank > MAX_SEARCH_CANDIDATES:
            return False
        shape = tuple(match[name] is not None for name in ("seldepth", "nps", "hashfull", "time"))
        if self._batch and self._shape != shape:
            return False
        self._shape = shape
        self._batch.pop(rank, None)
        self._batch[rank] = text
        return True

    def take(self) -> tuple[str, ...]:
        batch = tuple(self._batch.values())
        self._batch.clear()
        return batch


_PROGRESS_FIELDS = tuple(
    field.name for field in fields(SearchProgress) if field.name not in ("depth", "seldepth")
)


class SearchInfoAccumulator:
    """Keep at most three samples per rank for a single search.

    Score and PV samples may have different origins. A pair always references a
    single received line. The caller owns this accumulator on one thread.
    """

    def __init__(self, context: SearchContext) -> None:
        self._context = context
        self._progress = SearchProgress()
        self._latest_progress_info: USISearchInfo | None = None
        self._candidates: dict[int, RankedSearchResult] = {}
        self._sequence = 0

    def update(self, info: USISearchInfo) -> bool:
        if not 1 <= info.rank <= MAX_SEARCH_CANDIDATES:
            return False
        changes = {
            name: value for name in _PROGRESS_FIELDS
            if (value := getattr(info.progress, name)) is not None
        }
        depth, seldepth = info.progress.depth, info.progress.seldepth
        if info.rank == 1 and (depth is not None or seldepth is not None):
            changes.update(depth=depth, seldepth=seldepth)
        if changes:
            self._progress = replace(self._progress, **changes)
            self._latest_progress_info = info

        has_score = info.score is not None
        has_pv = info.pv is not None
        if not (has_score or has_pv):
            return bool(changes)

        self._sequence += 1
        black_score = normalize_score(info.score, self._context.position.side_to_move) if has_score else None
        sample = SearchSample(self._sequence, info, black_score)
        previous = self._candidates.get(info.rank)
        if previous is None:
            previous = RankedSearchResult(info.rank)
        self._candidates[info.rank] = RankedSearchResult(
            info.rank,
            sample if has_score else previous.latest_score,
            sample if has_pv else previous.latest_pv,
            sample if black_score is not None and info.pv else previous.latest_pair,
        )
        return True

    def snapshot(self) -> SearchSnapshot:
        return SearchSnapshot(
            self._context, self._progress,
            tuple(self._candidates[rank] for rank in sorted(self._candidates)),
            self._latest_progress_info,
        )
