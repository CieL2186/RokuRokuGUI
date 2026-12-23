"""Analysis results keyed by positions in an immutable recorded game."""

from collections import Counter
from dataclasses import dataclass, field
from enum import Enum

from source.core.move import Move
from source.engine.analysis_files import AnalysisFiles
from source.engine.search_info import CentipawnScore, MateScore, SearchEngine, SearchUpdate
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.usi_parser import BestMoveKind, BestMoveResponse, ScoreBound, SearchProgress, USIIdentity, WinDrawLoss
from source.kifu.model import PlacementOnlyRecord
from source.kifu.replay import PreparedReplay, ReplaySession


class RecordAnalysisScope(Enum):
    ALL = "all"
    PLACEMENT = "placement"
    BATTLE = "battle"
    RANGE = "range"


@dataclass(frozen=True, slots=True)
class RecordAnalysisRange:
    scope: RecordAnalysisScope = RecordAnalysisScope.ALL
    first: int | None = None
    last: int | None = None

    def resolve(self, replay: PreparedReplay) -> range:
        boundary, end = replay.placement_plies, replay.total_plies
        if self.scope is RecordAnalysisScope.RANGE:
            if (type(self.first) is not int or type(self.last) is not int
                    or not 0 <= self.first <= self.last <= end):
                raise ValueError("解析範囲は棋譜の局面番号で指定してください。")
            return range(self.first, self.last + 1)
        if self.first is not None or self.last is not None:
            raise ValueError("開始・終了局面は指定手数範囲で使えます。")
        if self.scope is RecordAnalysisScope.PLACEMENT:
            if boundary is None:
                raise ValueError("配置順未記録のため、配置フェーズを選択できません。")
            return range(boundary + 1)
        if self.scope is RecordAnalysisScope.BATTLE:
            if isinstance(replay.record, PlacementOnlyRecord):
                raise ValueError("この棋譜には対局フェーズがありません。")
            return range(boundary or 0, end + 1)
        if self.scope is RecordAnalysisScope.ALL:
            return range(end + 1)
        raise ValueError("棋譜解析の範囲が不正です。")


class PositionAnalysisStatus(Enum):
    OUT_OF_SCOPE = "out_of_scope"
    PENDING = "pending"
    COMPLETE = "complete"
    NO_SCORE = "no_score"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class PositionWinRate:
    engine: SearchEngine
    wdl: WinDrawLoss
    pv_first: str
    depth: int | None


@dataclass(frozen=True, slots=True)
class PositionCandidate:
    rank: int
    score: CentipawnScore | MateScore | None
    progress: SearchProgress
    pv: str | None
    pv_truncated: bool
    win_rate: PositionWinRate | None = None


@dataclass(frozen=True, slots=True)
class PositionAnalysis:
    status: PositionAnalysisStatus
    score: CentipawnScore | MateScore | None = None
    depth: int | None = None
    reply: BestMoveResponse | None = None
    candidates: tuple[PositionCandidate, ...] = ()
    reason: str | None = None
    progress: SearchProgress | None = None
    score_pv_first: str | None = None
    @property
    def win_rate(self) -> PositionWinRate | None:
        return self.candidates[0].win_rate if self.candidates and self.candidates[0].rank == 1 else None

    @classmethod
    def from_update(cls, update: SearchUpdate) -> "PositionAnalysis":
        if update.reply is None or update.reply.kind is BestMoveKind.INVALID:
            raise ValueError("探索が正常に完了していません。")
        candidates = []
        primary = None
        for row in update.snapshot.candidates:
            if row.rank == 1:
                primary = row.latest_score
            if (sample := row.analysis_sample) is not None:
                info = sample.info
                pv = " ".join(info.pv) if info.pv else None
                win_rate = None
                if sample is row.latest_wdl and sample.black_wdl is not None and info.pv:
                    win_rate = PositionWinRate(update.snapshot.context.engine, sample.black_wdl,
                                              info.pv[0], info.progress.depth)
                candidates.append(PositionCandidate(row.rank, sample.black_score, info.progress, pv,
                                                    info.pv_truncated, win_rate))

        score = primary.black_score if primary is not None else None
        depth = primary.info.progress.depth if score is not None else update.snapshot.progress.depth
        status = PositionAnalysisStatus.COMPLETE if score is not None else PositionAnalysisStatus.NO_SCORE
        score_pv = primary.info.pv if score is not None else None
        return cls(status, score, depth, update.reply, tuple(candidates), progress=update.snapshot.progress,
                   score_pv_first=score_pv[0] if score_pv else None)


_PENDING = PositionAnalysis(PositionAnalysisStatus.PENDING)
_OUT_OF_SCOPE = PositionAnalysis(PositionAnalysisStatus.OUT_OF_SCOPE)


@dataclass(frozen=True, slots=True)
class RecordEngineProfile:
    executable: str
    identity: USIIdentity | None
    candidates: int | None
    files: AnalysisFiles | None
    wdl_enabled: bool | None = None

    @property
    def verifiable(self) -> bool:
        return self.files is not None and self.files.verifiable and self.identity is not None and self.candidates is not None


@dataclass(frozen=True, slots=True)
class RecordAnalysis:
    prepared: PreparedReplay
    selection: RecordAnalysisRange = RecordAnalysisRange()
    settings: AnalysisSearchSettings = AnalysisSearchSettings()
    plies: range = field(init=False)
    revision: int = field(init=False, default=0, compare=False)
    _results: dict[int, PositionAnalysis] = field(init=False, default_factory=dict, repr=False, compare=False)
    _counts: Counter[PositionAnalysisStatus] = field(init=False, default_factory=Counter, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.settings.mode is AnalysisSearchMode.INFINITE:
            raise ValueError("棋譜解析は固定時間・固定深さ・固定ノード数で行ってください。")
        object.__setattr__(self, "plies", self.selection.resolve(self.prepared))

    @property
    def processed_count(self) -> int:
        return len(self._results)

    def has_experimental_wdl(self) -> bool:
        return any(candidate.win_rate is not None and candidate.win_rate.wdl.experimental is not None
                   for result in self._results.values() for candidate in result.candidates)

    def count(self, status: PositionAnalysisStatus) -> int:
        return self._counts[status]

    def needs_search(self, ply: int) -> bool:
        return self.result(ply).status in (PositionAnalysisStatus.PENDING, PositionAnalysisStatus.FAILED)

    def saved_results(self) -> tuple[tuple[int, PositionAnalysis], ...]:
        return tuple(sorted(self._results.items()))

    def result(self, ply: int) -> PositionAnalysis:
        if type(ply) is not int or not 0 <= ply <= self.prepared.total_plies:
            raise ValueError("棋譜の局面番号が範囲外です。")
        return self._results.get(ply, _PENDING) if ply in self.plies else _OUT_OF_SCOPE

    def store_result(self, ply: int, result: PositionAnalysis) -> None:
        current = self.result(ply)
        if current.status not in (PositionAnalysisStatus.PENDING, PositionAnalysisStatus.FAILED):
            raise ValueError("対象外または確定済みの局面には結果を登録できません。")
        if result.status in (PositionAnalysisStatus.PENDING, PositionAnalysisStatus.OUT_OF_SCOPE):
            raise ValueError("確定した解析結果を指定してください。")
        self._results[ply] = result
        if current.status is PositionAnalysisStatus.FAILED:
            self._counts[current.status] -= 1
        self._counts[result.status] += 1
        object.__setattr__(self, "revision", self.revision + 1)

    def actual_move(self, ply: int) -> Move | None:
        # Positions use the number of moves already made. The actual choice comes next.
        replay = ReplaySession(self.prepared, ply)
        return replay.last_move if replay.step(1) else None

    def matches_best_move(self, ply: int) -> bool | None:
        reply = self.result(ply).reply
        move = self.actual_move(ply)
        if reply is None or reply.kind is not BestMoveKind.MOVE or move is None:
            return None
        return move == reply.move

    def evaluation_change(self, ply: int) -> int | None:
        score = self.result(ply).score
        if ply == self.prepared.total_plies:
            return None
        following = self.result(ply + 1).score
        if (isinstance(score, CentipawnScore) and score.bound is ScoreBound.EXACT
                and isinstance(following, CentipawnScore) and following.bound is ScoreBound.EXACT):
            return following.value - score.value
        return None
