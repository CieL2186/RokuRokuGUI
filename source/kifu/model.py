"""Immutable data used to save and view one game of 66 shogi."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from source.core.move import Move
from source.core.position import Position
from source.core.rules import PROMOTION_ZONE_RANKS
from source.engine.search_limits import SearchSettings


_SQUARES = tuple(Position.create_empty_board())
_SIDES = ("black", "white")
_DROPPABLE = frozenset("PLNSGBR")
KI2_METADATA_VERSION = 1


def _optional_type(value: object, expected: type, label: str) -> None:
    if value is not None and type(value) is not expected:
        raise ValueError(f"{label}の型が不正です。")


def _optional_int(value: int | None, label: str, minimum: int = 0, maximum: int | None = None) -> None:
    _optional_type(value, int, label)
    if value is not None and (value < minimum or (maximum is not None and value > maximum)):
        raise ValueError(f"{label}が範囲外です。")


@dataclass(frozen=True, slots=True)
class InitialPosition:
    """The position at ply zero, with squares in Position.create_empty_board() order."""

    squares: tuple[str | None, ...]
    black_hand: tuple[tuple[str, int], ...]
    white_hand: tuple[tuple[str, int], ...]
    side_to_move: str
    promotion_ranks: int = PROMOTION_ZONE_RANKS

    def __post_init__(self) -> None:
        object.__setattr__(self, "squares", tuple(self.squares))
        for field in ("black_hand", "white_hand"):
            entries = tuple(tuple(entry) for entry in getattr(self, field))
            hand = dict(entries)
            if len(hand) != len(entries):
                raise ValueError("持ち駒の駒種が重複しています。")
            object.__setattr__(self, field, entries)
        validated = self.to_position()
        object.__setattr__(self, "black_hand", tuple(sorted(validated.hands["black"].items())))
        object.__setattr__(self, "white_hand", tuple(sorted(validated.hands["white"].items())))

    @classmethod
    def from_state(
        cls,
        board: Mapping[str, str | None],
        hands: Mapping[str, Mapping[str, int]],
        side_to_move: str,
        *,
        promotion_ranks: int = PROMOTION_ZONE_RANKS,
    ) -> InitialPosition:
        if not isinstance(board, Mapping) or board.keys() != set(_SQUARES):
            raise ValueError("盤面は6×6の全座標が必要です。")
        if (not isinstance(hands, Mapping) or hands.keys() != set(_SIDES)
                or any(not isinstance(hand, Mapping) for hand in hands.values())):
            raise ValueError("先手・後手の持ち駒が必要です。")
        return cls(
            tuple(board[square] for square in _SQUARES),
            tuple(hands["black"].items()),
            tuple(hands["white"].items()),
            side_to_move,
            promotion_ranks,
        )

    def to_position(self, *, keep_undo: bool = True) -> Position:
        return Position.from_battle_state(
            dict(zip(_SQUARES, self.squares, strict=True)),
            {"black": dict(self.black_hand), "white": dict(self.white_hand)},
            self.side_to_move,
            promotion_ranks=self.promotion_ranks,
            keep_undo=keep_undo,
        )


class RecordState(Enum):
    UNKNOWN = "unknown"
    IN_PROGRESS = "in_progress"
    INTERRUPTED = "interrupted"
    FINISHED = "finished"


class RecordOutcome(Enum):
    BLACK_WIN = "black"
    WHITE_WIN = "white"
    DRAW = "draw"
    NO_OUTCOME = "no_outcome"


class RecordedEndReason(Enum):
    CHECKMATE = "checkmate"
    RESIGNATION = "resignation"
    TIMEOUT = "timeout"
    ILLEGAL_MOVE = "illegal_move"
    ENGINE_ERROR = "engine_error"
    INTERNAL_ERROR = "internal_error"
    INTERRUPTED = "interrupted"
    NO_LEGAL_MOVE = "no_legal_move"
    REPETITION = "repetition"
    PERPETUAL_CHECK = "perpetual_check"
    MUTUAL_PERPETUAL_CHECK = "mutual_perpetual_check"
    MUTUAL_ENTRY = "mutual_entry"


class RecordedAdjudication(Enum):
    RESTART = "restart"
    SWAP = "swap"
    BLACK_LOSES = "black_loses"
    WHITE_LOSES = "white_loses"
    IMPASSE = "impasse"


_WIN_REASONS = frozenset({
    RecordedEndReason.CHECKMATE, RecordedEndReason.RESIGNATION, RecordedEndReason.TIMEOUT,
    RecordedEndReason.ILLEGAL_MOVE, RecordedEndReason.PERPETUAL_CHECK,
})
_NO_OUTCOME_REASONS = frozenset({
    RecordedEndReason.ENGINE_ERROR, RecordedEndReason.INTERNAL_ERROR,
    RecordedEndReason.NO_LEGAL_MOVE, RecordedEndReason.MUTUAL_PERPETUAL_CHECK,
})
_ADJUDICATED_REASONS = frozenset({RecordedEndReason.REPETITION, RecordedEndReason.MUTUAL_ENTRY})
_ADJUDICATED_OUTCOMES = {
    RecordedAdjudication.RESTART: RecordOutcome.DRAW,
    RecordedAdjudication.SWAP: RecordOutcome.DRAW,
    RecordedAdjudication.BLACK_LOSES: RecordOutcome.WHITE_WIN,
    RecordedAdjudication.WHITE_LOSES: RecordOutcome.BLACK_WIN,
}


@dataclass(frozen=True, slots=True)
class ImpasseScore:
    threshold: int | None = None
    black_points: int | None = None
    white_points: int | None = None
    valid: bool | None = None

    def __post_init__(self) -> None:
        _optional_int(self.threshold, "持将棋の基準点", 1, 15)
        _optional_int(self.black_points, "先手の得点", maximum=30)
        _optional_int(self.white_points, "後手の得点", maximum=30)
        _optional_type(self.valid, bool, "採点の有効性")
        if self.valid is not False and self.black_points is not None and self.white_points is not None:
            if self.black_points + self.white_points != 30:
                raise ValueError("持将棋の合計は30点です。")

    def outcome(self) -> RecordOutcome | None:
        if self.valid is False:
            return RecordOutcome.NO_OUTCOME
        if self.threshold is None or self.black_points is None or self.white_points is None:
            return None
        if self.black_points < self.threshold:
            return RecordOutcome.WHITE_WIN
        if self.white_points < self.threshold:
            return RecordOutcome.BLACK_WIN
        return RecordOutcome.DRAW


@dataclass(frozen=True, slots=True)
class RecordedResult:
    """Result declared by the record, with an optional recorded cause."""

    state: RecordState = RecordState.UNKNOWN
    outcome: RecordOutcome | None = None
    reason: RecordedEndReason | None = None
    adjudication: RecordedAdjudication | None = None
    impasse: ImpasseScore | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, RecordState):
            raise ValueError("対局状態が不正です。")
        _optional_type(self.outcome, RecordOutcome, "勝敗")
        _optional_type(self.reason, RecordedEndReason, "終局理由")
        _optional_type(self.adjudication, RecordedAdjudication, "裁定方式")
        _optional_type(self.impasse, ImpasseScore, "持将棋の採点")
        if self.state is not RecordState.FINISHED:
            allowed_reason = RecordedEndReason.INTERRUPTED if self.state is RecordState.INTERRUPTED else None
            if (self.outcome is not None or self.reason not in (None, allowed_reason)
                    or self.adjudication is not None or self.impasse is not None):
                raise ValueError("対局状態と結果が一致しません。")
            return

        if self.outcome is None or self.reason is RecordedEndReason.INTERRUPTED:
            raise ValueError("終局済みの棋譜には終局結果が必要です。")
        if self.reason in _WIN_REASONS and self.outcome not in (RecordOutcome.BLACK_WIN, RecordOutcome.WHITE_WIN):
            raise ValueError("終局理由には勝者が必要です。")
        if self.reason in _NO_OUTCOME_REASONS and self.outcome is not RecordOutcome.NO_OUTCOME:
            raise ValueError("終局理由と勝敗が一致しません。")
        if self.adjudication is not None or self.impasse is not None:
            if self.reason is not None and self.reason not in _ADJUDICATED_REASONS:
                raise ValueError("終局理由と裁定情報が一致しません。")
        expected = _ADJUDICATED_OUTCOMES.get(self.adjudication)
        if self.impasse is not None:
            if self.adjudication not in (None, RecordedAdjudication.IMPASSE):
                raise ValueError("持将棋の採点と裁定方式が一致しません。")
            expected = self.impasse.outcome()
        if expected is not None and expected is not self.outcome:
            raise ValueError("裁定情報と勝敗が一致しません。")


class PlayerKind(Enum):
    HUMAN = "human"
    AI = "ai"


@dataclass(frozen=True, slots=True)
class EngineIdentity:
    name: str | None = None
    author: str | None = None
    version: str | None = None

    def __post_init__(self) -> None:
        for value in (self.name, self.author, self.version):
            _optional_type(value, str, "エンジン識別情報")


@dataclass(frozen=True, slots=True)
class RecordedPlayer:
    name: str | None = None
    kind: PlayerKind | None = None
    engine: EngineIdentity | None = None
    search: SearchSettings | None = None

    def __post_init__(self) -> None:
        _optional_type(self.name, str, "対局者名")
        _optional_type(self.kind, PlayerKind, "対局者の種類")
        _optional_type(self.engine, EngineIdentity, "エンジン識別情報")
        _optional_type(self.search, SearchSettings, "探索設定")
        if self.kind is PlayerKind.HUMAN and (self.engine is not None or self.search is not None):
            raise ValueError("人間の対局者にはエンジンや探索設定を指定できません。")


class ClockMode(Enum):
    NONE = "none"
    MAIN_TIME = "main_time"
    BYOYOMI = "byoyomi"
    INCREMENT = "increment"


@dataclass(frozen=True, slots=True)
class SeatTimes:
    black_ms: int | None = None
    white_ms: int | None = None

    def __post_init__(self) -> None:
        _optional_int(self.black_ms, "先手の時間")
        _optional_int(self.white_ms, "後手の時間")


@dataclass(frozen=True, slots=True)
class RecordedClockSettings:
    mode: ClockMode | None = None
    main: SeatTimes | None = None
    byoyomi: SeatTimes | None = None
    increment: SeatTimes | None = None
    lose_on_time: bool | None = None

    def __post_init__(self) -> None:
        _optional_type(self.mode, ClockMode, "時計方式")
        for value in (self.main, self.byoyomi, self.increment):
            _optional_type(value, SeatTimes, "時計初期値")
        _optional_type(self.lose_on_time, bool, "時間切れ負け")


class ClockSampleKind(Enum):
    SAVE = "save"
    END = "end"


@dataclass(frozen=True, slots=True)
class RecordedClockSnapshot:
    kind: ClockSampleKind
    committed: SeatTimes | None = None
    visible_side: str | None = None
    visible_remaining_ms: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ClockSampleKind):
            raise ValueError("時計の記録時点が不正です。")
        _optional_type(self.committed, SeatTimes, "確定時計残高")
        _optional_int(self.visible_remaining_ms, "表示時計残高")
        if self.visible_side is None and self.visible_remaining_ms is None:
            return
        if (self.kind is ClockSampleKind.END or type(self.visible_side) is not str
                or self.visible_side not in _SIDES or self.visible_remaining_ms is None):
            raise ValueError("進行中の表示時計残高には対象席と残り時間が必要です。")


@dataclass(frozen=True, slots=True)
class RecordedEndSettings:
    mutual_entry_enabled: bool | None = None
    mutual_entry_plies: int | None = None
    impasse_scoring_enabled: bool | None = None
    impasse_threshold: int | None = None
    repetition_adjudication: RecordedAdjudication | None = None
    mutual_entry_adjudication: RecordedAdjudication | None = None
    automatic_restart: bool | None = None
    restart_limit: int | None = None

    def __post_init__(self) -> None:
        for value in (self.mutual_entry_enabled, self.impasse_scoring_enabled, self.automatic_restart):
            _optional_type(value, bool, "終局条件の有効性")
        _optional_int(self.mutual_entry_plies, "相入玉の継続手数", 1, 10_000)
        _optional_int(self.impasse_threshold, "持将棋の基準点", 1, 15)
        _optional_int(self.restart_limit, "指し直し上限", 1, 100)
        for value in (self.repetition_adjudication, self.mutual_entry_adjudication):
            _optional_type(value, RecordedAdjudication, "裁定方式")
        if self.impasse_scoring_enabled is False and (
            self.repetition_adjudication is RecordedAdjudication.IMPASSE
            or (self.mutual_entry_enabled is True and self.mutual_entry_adjudication is RecordedAdjudication.IMPASSE)
        ):
            raise ValueError("持将棋の裁定には点数判定が必要です。")


@dataclass(frozen=True, slots=True)
class RecordMetadata:
    version: int = KI2_METADATA_VERSION
    clock_settings: RecordedClockSettings | None = None
    clock_snapshot: RecordedClockSnapshot | None = None
    end_settings: RecordedEndSettings | None = None

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != KI2_METADATA_VERSION:
            raise ValueError("未対応の棋譜追加情報の版です。")
        _optional_type(self.clock_settings, RecordedClockSettings, "時計初期設定")
        _optional_type(self.clock_snapshot, RecordedClockSnapshot, "時計残高")
        _optional_type(self.end_settings, RecordedEndSettings, "終局条件設定")


@dataclass(frozen=True, slots=True)
class GameRecord:
    initial_position: InitialPosition
    moves: tuple[Move, ...] = ()
    black: RecordedPlayer = RecordedPlayer()
    white: RecordedPlayer = RecordedPlayer()
    started_at: datetime | None = None
    result: RecordedResult = RecordedResult()
    metadata: RecordMetadata | None = None

    def __post_init__(self) -> None:
        for value, expected, label in (
            (self.initial_position, InitialPosition, "開始局面"),
            (self.black, RecordedPlayer, "先手"),
            (self.white, RecordedPlayer, "後手"),
            (self.result, RecordedResult, "対局結果"),
        ):
            if type(value) is not expected:
                raise ValueError(f"{label}の型が不正です。")
        _optional_type(self.started_at, datetime, "開始日時")
        _optional_type(self.metadata, RecordMetadata, "棋譜追加情報")
        if self.started_at is not None and self.started_at.tzinfo is not None:
            offset = self.started_at.utcoffset()
            fixed_zone = timezone(offset) if offset is not None else None
            object.__setattr__(self, "started_at", self.started_at.replace(tzinfo=fixed_zone))
        moves = tuple(self.moves)
        for move in moves:
            if type(move) is not Move or not _has_valid_move_shape(move):
                raise ValueError("棋譜の着手の形式が不正です。")
        object.__setattr__(self, "moves", moves)

    @property
    def plies(self) -> int:
        return len(self.moves)


def _has_valid_move_shape(move: Move) -> bool:
    if type(move.to_square) is not str or move.to_square not in _SQUARES or type(move.promote) is not bool:
        return False
    if move.is_drop:
        return (move.from_square is None and type(move.drop_piece) is str
                and move.drop_piece in _DROPPABLE and not move.promote)
    return (type(move.from_square) is str and move.from_square in _SQUARES
            and move.from_square != move.to_square)
