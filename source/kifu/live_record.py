"""Immutable snapshots taken at the live match's committed boundaries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from source.controller.end_settings import Adjudication
from source.engine.search_limits import effective_search_settings
from source.core.position import Position, PositionKey
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind
from source.kifu.model import (
    ClockMode, ClockSampleKind, EngineIdentity, GameRecord, ImpasseScore, InitialPosition,
    PlayerKind, RecordedAdjudication, RecordedClockSettings, RecordedClockSnapshot,
    RecordedEndReason, RecordedEndSettings, RecordedPlayer, RecordedResult, RecordMetadata,
    RecordOutcome, RecordState, SeatTimes,
)

if TYPE_CHECKING:
    from source.controller.game_controller import AIPlayer, HumanPlayer
    from source.controller.match_clock import MatchClock
    from source.controller.match_controller import MatchController, MatchResult


@dataclass(frozen=True, slots=True)
class BattleStart:
    board: tuple[tuple[str, str | None], ...]
    black_hand: tuple[tuple[str, int], ...]
    white_hand: tuple[tuple[str, int], ...]
    side: str
    history_boundary: int

    @classmethod
    def capture(cls, position: Position) -> BattleStart:
        # Capture at the commit point. Validate inventory when a record is requested,
        # so malformed positions supplied by an external caller do not impede play.
        return cls(tuple(position.board.items()), tuple(position.hands["black"].items()),
                   tuple(position.hands["white"].items()), position.side_to_move, len(position.move_history))

    def initial_position(self) -> InitialPosition:
        return InitialPosition.from_state(
            dict(self.board), {"black": dict(self.black_hand), "white": dict(self.white_hand)}, self.side,
        )


@dataclass(frozen=True, slots=True)
class CapturedGameRecord:
    record: GameRecord
    position_key: PositionKey
    match_id: int
    series_id: int


_ADJUDICATIONS = {
    Adjudication.RESTART: RecordedAdjudication.RESTART,
    Adjudication.SWAP: RecordedAdjudication.SWAP,
    Adjudication.BLACK_LOSES: RecordedAdjudication.BLACK_LOSES,
    Adjudication.WHITE_LOSES: RecordedAdjudication.WHITE_LOSES,
    Adjudication.IMPASSE: RecordedAdjudication.IMPASSE,
}


def recorded_result(result: MatchResult | None) -> RecordedResult:
    if result is None:
        return RecordedResult(RecordState.IN_PROGRESS)
    reason = RecordedEndReason(result.reason.value)
    if reason is RecordedEndReason.INTERRUPTED:
        return RecordedResult(RecordState.INTERRUPTED, reason=reason)
    outcome = RecordOutcome.NO_OUTCOME if result.outcome.value is None else RecordOutcome(result.outcome.value)
    decision = result.impasse
    score = None
    if decision is not None:
        points = decision.points
        score = ImpasseScore(
            decision.threshold, points.black if points else None, points.white if points else None,
            valid=decision.invalid_reason is None,
        )
    return RecordedResult(RecordState.FINISHED, outcome, reason, _ADJUDICATIONS.get(result.adjudication), score)


def _recorded_player(
    player: AIPlayer | HumanPlayer, name: str | None, clock: MatchClock | None, match_id: int,
) -> RecordedPlayer:
    if player.is_human:
        return RecordedPlayer(name=name, kind=PlayerKind.HUMAN)
    identity = player.identity_for_match(match_id)
    engine = EngineIdentity(identity.name, identity.author, identity.version) if identity is not None else None
    return RecordedPlayer(name, PlayerKind.AI, engine, effective_search_settings(clock, player.search_settings))


def _metadata(match: MatchController) -> RecordMetadata:
    end = match.end_settings
    end_settings = RecordedEndSettings(
        mutual_entry_enabled=end.mutual_entry_enabled, mutual_entry_plies=end.mutual_entry_plies,
        impasse_scoring_enabled=end.impasse_scoring_enabled, impasse_threshold=end.impasse_threshold,
        repetition_adjudication=_ADJUDICATIONS.get(end.repetition_adjudication),
        mutual_entry_adjudication=_ADJUDICATIONS.get(end.mutual_entry_adjudication),
        automatic_restart=end.automatic_restart, restart_limit=end.restart_limit,
    )
    clock = match.match_clock
    if clock is None:
        return RecordMetadata(end_settings=end_settings)

    mode = ClockMode(clock.time_mode)
    settings = RecordedClockSettings(
        mode=mode, main=SeatTimes(*clock.initial_main_ms) if mode in (ClockMode.MAIN_TIME, ClockMode.INCREMENT) else None,
        byoyomi=SeatTimes(clock.byoyomi_ms["black"], clock.byoyomi_ms["white"]) if mode is ClockMode.BYOYOMI else None,
        increment=SeatTimes(clock.increment_ms["black"], clock.increment_ms["white"]) if mode is ClockMode.INCREMENT else None,
        lose_on_time=clock.lose_on_time,
    )
    ended = match.is_ended()
    visible_side = clock.current_side if not ended else None
    visible = clock.visible_remaining_ms(visible_side) if visible_side is not None else None
    remaining = clock.snapshot_remaining()
    snapshot = RecordedClockSnapshot(
        ClockSampleKind.END if ended else ClockSampleKind.SAVE,
        committed=SeatTimes(remaining["black"], remaining["white"]) if mode is not ClockMode.NONE else None,
        visible_side=visible_side if visible is not None else None, visible_remaining_ms=visible,
    )
    return RecordMetadata(clock_settings=settings, clock_snapshot=snapshot, end_settings=end_settings)


def capture_live_record(
    match: MatchController, *, series_id: int, black_name: str | None, white_name: str | None,
) -> CapturedGameRecord:
    position = match.position
    if position.get_phase() != "対局":
        raise Ki2SaveError(Ki2SaveErrorKind.PLACEMENT_INCOMPLETE, "capture", "配置が完了していません。")
    start = match.battle_start
    if start is None or len(position.move_history) < start.history_boundary:
        raise Ki2SaveError(Ki2SaveErrorKind.RECORD, "capture", "配置完了局面または着手の境界が確定していません。")
    if match.is_ended() != (match.result is not None):
        raise Ki2SaveError(Ki2SaveErrorKind.RECORD, "capture", "対局の状態と終局結果が一致しません。")
    try:
        record = GameRecord(
            start.initial_position(), position.move_history[start.history_boundary:],
            black=_recorded_player(match.black_player, black_name, match.match_clock, match.match_id),
            white=_recorded_player(match.white_player, white_name, match.match_clock, match.match_id),
            started_at=match.started_at, result=recorded_result(match.result), metadata=_metadata(match),
        )
        return CapturedGameRecord(record, position.repetition_key(), match.match_id, series_id)
    except (ValueError, TypeError, KeyError) as exc:
        raise Ki2SaveError(Ki2SaveErrorKind.RECORD, "capture", f"棋譜用データを取得できません（{exc}）。") from exc
