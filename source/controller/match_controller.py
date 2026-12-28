from __future__ import annotations

from enum import Enum
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import wraps
import logging
from math import ceil
import time

from source.core.impasse import (
    ImpasseDecision,
    InvalidImpassePosition,
    adjudicate_impasse,
    is_mutual_entry,
    score_impasse,
)
from source.controller.end_settings import Adjudication, EndSettings
from source.core.move import Move
from source.core.position import Position
from source.controller.match_clock import MatchClock
from source.controller.match_search_info import MatchSearchInfo, SearchStatus
from source.controller.repetition_history import RepetitionEntry, RepetitionHistory
from source.engine.search_info import SearchContext, SearchEngine, SearchMailbox, SearchPosition
from source.engine.search_request import SearchRequest, SearchStop
from source.kifu.live_record import BattleStart
from source.kifu.model import STANDARD_PLACEMENT_ORIGIN
from source.debug_log import LogKind


class GameState(Enum):
    PREPARING = "preparing"
    READY = "ready"
    WAIT_HUMAN = "wait_human"
    WAIT_AI = "wait_ai"
    WAIT_AI_MOVE = "wait_ai_move"
    PAUSING = "pausing"
    PAUSED = "paused"
    ENDED = "ended"


AI_MOVE_MIN_MS_VALUES = (0, 500, 1000, 2000, 3000)


def validate_ai_move_min_ms(value: object) -> int:
    if type(value) is not int or value not in AI_MOVE_MIN_MS_VALUES:
        raise ValueError("AI着手の最短時間は0、500、1000、2000、3000msのいずれかです。")
    return value


@dataclass(frozen=True)
class PendingAiMove:
    request: SearchRequest
    move: Move
    turn_id: int
    revision: int
    phase: str
    due_at: float


@dataclass(frozen=True)
class PausedTurn:
    previous_state: GameState
    remaining_wait: float | None


class MatchOutcome(Enum):
    BLACK_WIN = "black"
    WHITE_WIN = "white"
    DRAW = "draw"
    NO_OUTCOME = None


class EndReason(Enum):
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


@dataclass(frozen=True)
class MatchResult:
    outcome: MatchOutcome
    reason: EndReason
    side: str | None = None
    detail: str = ""
    impasse: ImpasseDecision | None = None
    adjudication: Adjudication | None = None


@dataclass(frozen=True)
class HumanTurn:
    match_id: int
    turn_id: int
    side: str
    pause_generation: int = 0


def _committing_match_state(method):
    @wraps(method)
    def update(self, *args, **kwargs):
        if not self._commit_depth:
            self._revision += 1
        self._commit_depth += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            self._commit_depth -= 1
    return update


class MatchController:
    def __init__(
        self,
        on_position_changed: Callable[[Position], None] | None = None,
        on_move_played: Callable[[str, Move], None] | None = None,
        on_status_changed: Callable[[str], None] | None = None,
        on_game_over: Callable[[str | None], None] | None = None,
        on_end_committed: Callable[[GameState, MatchResult], None] | None = None,
        *,
        now: Callable[[], float] | None = None,
        schedule_ai_move: Callable[[int, Callable[[], None]], Callable[[], None]] | None = None,
        on_ai_log: Callable[[SearchRequest, LogKind, Move | str], None] | None = None,
        pending_elapsed_ms: Callable[[SearchRequest], int | None] | None = None,
    ) -> None:
        self.position = Position()
        self.state = GameState.READY

        self.black_player = None
        self.white_player = None

        self.on_position_changed = on_position_changed
        self.on_move_played = on_move_played
        self.on_status_changed = on_status_changed
        self.on_game_over = on_game_over
        self._on_end_committed = on_end_committed
        self.match_clock: MatchClock | None = None
        self._match_id = 0
        self._turn_id = 0
        self.result: MatchResult | None = None
        self._search_id = 0
        self._active_search: SearchRequest | None = None
        self._reference_prefix: tuple[Move, ...] = ()
        self._reference_censor_at: int | None = None
        self.search_info = MatchSearchInfo()
        self._now = now or time.perf_counter
        self._schedule_ai_move = schedule_ai_move
        self._on_ai_log = on_ai_log
        self._pending_elapsed_ms = pending_elapsed_ms
        self._ai_move_min_ms = 0
        self._ai_move_due_at: float | None = None
        self._pending_ai_move: PendingAiMove | None = None
        self._cancel_ai_move_timer: Callable[[], None] | None = None
        self._ai_move_timer_generation = 0
        self._pause_generation = 0
        self._paused_turn: PausedTurn | None = None
        self._stopping_search: SearchStop | None = None
        self._clock_history: list[dict[str, int] | None] = []
        self.repetition_history = RepetitionHistory()
        self.end_settings = EndSettings()
        self.battle_start: BattleStart | None = None
        self._placement_start_position: Position | None = None
        self.started_at: datetime | None = None
        self._implicit_start = False
        self._commit_depth = 0
        self._revision = 0
        self._undo_generation = 0

    @property
    def match_id(self) -> int:
        return self._match_id

    @property
    def turn_id(self) -> int:
        return self._turn_id

    @property
    def capture_busy(self) -> bool:
        return self._commit_depth > 0

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def undo_generation(self) -> int:
        return self._undo_generation

    @property
    def has_active_search(self) -> bool:
        return self._active_search is not None

    @property
    def is_paused(self) -> bool:
        return self.state in (GameState.PAUSING, GameState.PAUSED)

    @property
    def stopping_search(self) -> SearchStop | None:
        return self._stopping_search

    @property
    def is_unstarted(self) -> bool:
        return (self._implicit_start and self.started_at is None and self.result is None
                and self.state is GameState.WAIT_HUMAN and self.position.phase == "配置"
                and not self.position.move_history)

    @property
    def started_explicitly(self) -> bool:
        return not self._implicit_start and self.started_at is not None

    @property
    def placement_origin_id(self) -> str | None:
        # Clock history adds one entry per committed move, even with no clock.
        if (self.position is self._placement_start_position
                and len(self.position.move_history) == len(self._clock_history)):
            return STANDARD_PLACEMENT_ORIGIN
        return None

    def setup_players(self, black_player, white_player) -> None:
        self._active_search = None
        self.black_player = black_player
        self.white_player = white_player

        self.black_player.set_match_controller(self)
        self.white_player.set_match_controller(self)

    def new_game(
        self, position: Position | None = None, *, defer_start: bool = False,
        end_settings: EndSettings = EndSettings(), implicit_start: bool = False,
        ai_move_min_ms: object = 0,
    ) -> None:
        minimum = validate_ai_move_min_ms(ai_move_min_ms)
        if minimum and self._schedule_ai_move is None:
            raise ValueError("AI着手の待機にはタイマーが必要です。")
        self._new_game(position, defer_start=defer_start, end_settings=end_settings,
                       implicit_start=implicit_start, ai_move_min_ms=minimum)

    @_committing_match_state
    def _new_game(
        self, position: Position | None, *, defer_start: bool,
        end_settings: EndSettings, implicit_start: bool, ai_move_min_ms: int,
    ) -> None:
        self._reference_prefix = ()
        self._reference_censor_at = None
        self._ai_move_min_ms = ai_move_min_ms
        self._discard_pending_ai_move()
        self._clear_pause()
        self._match_id += 1
        self.search_info.reset(self._match_id)
        self.result = None
        self.end_settings = end_settings
        self._active_search = None
        if self.match_clock is not None:
            self.match_clock.stop_current_turn()
        self.position = position if position is not None else Position()
        self._placement_start_position = self.position if position is None else None
        self.battle_start = None
        if self.position.phase == "対局" and not self.position.move_history:
            self.battle_start = BattleStart.capture(self.position)
        self.started_at = None
        self._implicit_start = implicit_start
        self._clock_history.clear()
        self.repetition_history = RepetitionHistory()
        self._seed_repetition_history()
        self.state = GameState.PREPARING if defer_start else GameState.READY
        self._notify_position()
        if not defer_start:
            self._record_prepared_start()
            self._set_status("新規対局を開始しました。")
            self.start_current_turn()

    def _record_prepared_start(self) -> None:
        if self.started_at is None and not self._implicit_start:
            self.started_at = datetime.now().replace(microsecond=0)

    @_committing_match_state
    def complete_preparation(self) -> None:
        if self.state == GameState.PREPARING:
            self._record_prepared_start()
            self.state = GameState.READY
            self.start_current_turn()

    def interrupt(self, message: str) -> None:
        self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERRUPTED, detail=message))

    def engine_failed(self, side: str, message: str) -> None:
        if not self.is_ended() and not self.check_timeout():
            self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.ENGINE_ERROR, side, message))

    def current_side(self) -> str:
        return self.position.get_side_to_move()

    def current_player(self):
        return self.black_player if self.current_side() == "black" else self.white_player

    def use_reference_continuation(self, prefix: tuple[Move, ...], censor_at: int) -> None:
        if self.state != GameState.PREPARING or self.position.move_history:
            raise ValueError("配布プリセットは対局準備中の初期局面からのみ適用できます。")
        self._reference_prefix = prefix
        self._reference_censor_at = censor_at
        self.end_settings = EndSettings()

    @_committing_match_state
    def start_current_turn(self) -> None:
        if self.state != GameState.READY:
            return

        try:
            result = self.position.get_game_result()
            # If in check, get_game_result has already searched legal replies.
            no_legal_move = result is None and self.position.is_stalemate()
        except Exception as exc:
            self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERNAL_ERROR,
                                       self.current_side(), str(exc)))
            return
        if result is not None:
            self._end_game(MatchResult(MatchOutcome(result), EndReason.CHECKMATE, self.current_side()))
            return
        if no_legal_move:
            self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.NO_LEGAL_MOVE, self.current_side()))
            return
        checkers = self.repetition_history.continuous_checkers()
        if checkers is not None:
            if len(checkers) == 1:
                self._lose(next(iter(checkers)), EndReason.PERPETUAL_CHECK)
            elif checkers:
                self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.MUTUAL_PERPETUAL_CHECK))
            else:
                self._adjudicate(EndReason.REPETITION, self.end_settings.repetition_adjudication)
            return

        plies = self.repetition_history.mutual_entry_plies
        if (self.end_settings.mutual_entry_enabled and plies is not None
                and plies >= self.end_settings.mutual_entry_plies and not self.position.is_in_check()):
            self._adjudicate(EndReason.MUTUAL_ENTRY, self.end_settings.mutual_entry_adjudication)
            return

        if self._reference_censor_at is not None and len(self.position.move_history) >= self._reference_censor_at:
            self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERRUPTED,
                                       detail=f"配布プリセットの未決着打ち切り（通算{self._reference_censor_at}手）。"))
            return

        player = self.current_player()
        if player is None:
            self._set_status("プレイヤーが設定されていません。")
            return

        side = self.position.get_side_to_move()
        started_at = None
        if not player.is_human and self._ai_move_min_ms:
            started_at = self._now()
            self._ai_move_due_at = started_at + self._ai_move_min_ms / 1000
        if self.match_clock is not None:
            if started_at is None:
                self.match_clock.start_turn(side)
            else:
                self.match_clock.start_turn(side, started_at=started_at, now=self._now)

        self._turn_id += 1
        if player.is_human:
            self.state = GameState.WAIT_HUMAN
            player.start_turn(self.position)
        else:
            self._start_ai_search(side, player)

    def _start_ai_search(self, side: str, player, *, resumed: bool = False) -> None:
        self.state = GameState.WAIT_AI
        self._search_id += 1
        request = SearchRequest(self._match_id, self._search_id, side)
        self._active_search = request
        player.start_turn(request)
        if self.is_current_search(request):
            if resumed:
                self._trace_ai(request, LogKind.SEARCH_RESTARTED, "同じ局面から探索を開始しました。")
            self._set_status(f"{self._side_label(side)} AIの手番です。")

    def phase_ply(self) -> int | None:
        confirmed = len(self.position.move_history)
        if self.position.phase == "配置":
            return confirmed + 1
        if self.battle_start is not None:
            return confirmed - self.battle_start.history_boundary + 1
        return None

    def open_search_info(self, request: SearchRequest, engine: SearchEngine, series_id: int | None) -> SearchMailbox | None:
        if not self.is_current_search(request):
            return None
        return self.search_info.begin(SearchContext(
            request.search_id, engine, SearchPosition.capture(self.position), len(self.position.move_history),
            phase_ply=self.phase_ply(), series_id=series_id, match_id=request.match_id, turn_id=self._turn_id,
            revision=self._revision, undo_generation=self._undo_generation,
        ))

    def can_pause(self) -> bool:
        return (not self.capture_busy and not self.is_unstarted
                and self.state in (GameState.WAIT_HUMAN, GameState.WAIT_AI, GameState.WAIT_AI_MOVE))

    def pause(self) -> bool:
        if not self.can_pause():
            return False
        state = self.state
        pending = self._pending_ai_move
        due = pending.due_at if pending is not None else self._ai_move_due_at
        now = self._now() if due is not None else None
        clock = self.match_clock
        if state != GameState.WAIT_AI_MOVE and clock is not None and clock.current_side is not None:
            if not clock.pause_current_turn(now=now):
                self._finish_timeout(clock.current_side)
                return False

        self._pause_generation += 1
        remaining = max(0.0, due - now) if due is not None and now is not None else None
        self._paused_turn = PausedTurn(state, remaining)
        request, self._active_search = self._active_search, None
        self._stop_ai_move_timer()
        if request is not None:
            self._stopping_search = SearchStop(request, self._pause_generation)
            self.state = GameState.PAUSING
            self.search_info.freeze(SearchStatus.STOPPING)
            self._trace_ai(request, LogKind.SEARCH_CANCELLED_FOR_PAUSE, "旧探索の着手受理を停止しました。")
            self._set_status("AIの停止処理中です。")
        else:
            self.state = GameState.PAUSED
            if pending is not None:
                self.search_info.freeze(SearchStatus.MOVE_PAUSED)
                self._trace_ai(pending.request, LogKind.AI_WAIT_PAUSED, pending.move)
            self._set_status("対局を一時停止しました。")
        return True

    def complete_pause(self, stop: SearchStop) -> bool:
        if self.state != GameState.PAUSING or stop != self._stopping_search:
            return False
        self._stopping_search = None
        self.state = GameState.PAUSED
        self.search_info.freeze(SearchStatus.CANCELLED)
        self._set_status("対局を一時停止しました。")
        return True

    def resume(self) -> bool:
        paused = self._paused_turn
        if self.state != GameState.PAUSED or paused is None or self.capture_busy:
            return False
        self._clear_pause()
        now = self._now()
        if paused.previous_state == GameState.WAIT_AI_MOVE:
            pending = self._pending_ai_move
            assert pending is not None and paused.remaining_wait is not None
            pending = replace(pending, due_at=now + paused.remaining_wait)
            self._pending_ai_move = pending
            self._ai_move_due_at = pending.due_at
            self.state = GameState.WAIT_AI_MOVE
            self.search_info.freeze(SearchStatus.MOVE_PENDING)
            self._arm_ai_move_timer(pending, now)
            self._trace_ai(pending.request, LogKind.AI_WAIT_RESUMED, pending.move)
            self._set_ai_move_waiting_status(pending.request.side)
            return True

        self._ai_move_due_at = None if paused.remaining_wait is None else now + paused.remaining_wait
        if self.match_clock is not None:
            self.match_clock.resume_current_turn(now=now if paused.remaining_wait is not None else None)
        player = self.current_player()
        if paused.previous_state == GameState.WAIT_HUMAN:
            self.state = GameState.WAIT_HUMAN
            player.start_turn(self.position)
        else:
            self._start_ai_search(self.current_side(), player, resumed=True)
        return True

    def _clear_pause(self) -> None:
        self._paused_turn = None
        self._stopping_search = None

    def is_current_search(self, request: SearchRequest) -> bool:
        return (
            self.state == GameState.WAIT_AI
            and self._active_search == request
            and self.current_side() == request.side
        )

    def submit_move(self, move: Move) -> bool:
        if self.state != GameState.WAIT_HUMAN:
            return False
        return self._apply_move(move)

    def submit_ai_move(self, request: SearchRequest, move: Move) -> bool:
        if not self.is_current_search(request):
            return False

        ply = len(self.position.move_history)
        if ply < len(self._reference_prefix):
            move = self._reference_prefix[ply]

        due_at = self._ai_move_due_at
        if due_at is None:
            return self._apply_move(move)

        if self.check_timeout():
            return False
        try:
            legal = self.position.is_legal_move(move)
        except Exception as exc:
            if not self.check_timeout():
                self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERNAL_ERROR,
                                           request.side, str(exc)))
            return False

        accepted_at = self._now()
        clock = self.match_clock
        elapsed = clock.elapsed_ms(now=accepted_at) if clock is not None else 0
        if clock is not None and clock.is_current_turn_timeout(elapsed_ms=elapsed):
            self._finish_timeout(request.side)
            return False
        if not legal:
            self._lose(request.side, EndReason.ILLEGAL_MOVE)
            return False
        if clock is not None:
            clock.freeze_current_turn(elapsed)
        self._trace_ai(request, LogKind.ACCEPTED, move)
        if accepted_at >= due_at:
            return self._apply_move(move, ai_accepted=True)

        self._active_search = None
        self.state = GameState.WAIT_AI_MOVE
        self.search_info.freeze(SearchStatus.MOVE_PENDING)
        pending = PendingAiMove(request, move, self._turn_id, self._revision, self.position.phase, due_at)
        self._pending_ai_move = pending
        self._arm_ai_move_timer(pending, accepted_at)
        self._trace_ai(request, LogKind.WAITING, move)
        self._set_ai_move_waiting_status(request.side)
        return True

    def _set_ai_move_waiting_status(self, side: str) -> None:
        self._set_status(f"{self._side_label(side)} AIの着手を反映するまで待機中です。")

    def _arm_ai_move_timer(self, pending: PendingAiMove, now: float) -> None:
        assert self._schedule_ai_move is not None
        delay_ms = max(0, ceil((pending.due_at - now) * 1000))
        self._ai_move_timer_generation += 1
        generation = self._ai_move_timer_generation
        self._cancel_ai_move_timer = self._schedule_ai_move(
            delay_ms, lambda: self._on_ai_move_due(pending.request, generation),
        )

    def _on_ai_move_due(self, request: SearchRequest, generation: int) -> None:
        if generation != self._ai_move_timer_generation:
            return
        pending = self._pending_ai_move
        if pending is None or pending.request != request:
            return
        if (self.state != GameState.WAIT_AI_MOVE or request.match_id != self._match_id
                or request.side != self.current_side() or pending.turn_id != self._turn_id
                or pending.revision != self._revision
                or pending.phase != self.position.phase):
            self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERNAL_ERROR,
                                       request.side, "着手待機中に対局局面が変化しました。"))
            return

        now = self._now()
        self._stop_ai_move_timer()
        if now < pending.due_at:
            self._arm_ai_move_timer(pending, now)
            return

        # 履歴更新・表示の通知前に保留を消費し、再入や重複したタイマー通知を拒否する。
        self._pending_ai_move = None
        if not self._apply_move(pending.move, ai_request=request, ai_accepted=True):
            self._trace_ai(request, LogKind.CANCELLED, pending.move)

    def _stop_ai_move_timer(self) -> None:
        self._ai_move_timer_generation += 1
        cancel = self._cancel_ai_move_timer
        self._cancel_ai_move_timer = None
        if cancel is not None:
            cancel()

    def _discard_pending_ai_move(self) -> None:
        pending = self._pending_ai_move
        self._ai_move_due_at = None
        self._pending_ai_move = None
        self._stop_ai_move_timer()
        if pending is not None:
            self._trace_ai(pending.request, LogKind.CANCELLED, pending.move)

    def _trace_ai(self, request: SearchRequest | None, kind: LogKind, value: Move | str) -> None:
        if self._on_ai_log is not None and request is not None:
            self._on_ai_log(request, kind, value)

    def human_turn(self) -> HumanTurn | None:
        if self.state != GameState.WAIT_HUMAN:
            return None
        return HumanTurn(self._match_id, self._turn_id, self.current_side(), self._pause_generation)

    def submit_human_resignation(self, turn: HumanTurn) -> bool:
        if self.human_turn() != turn or self.check_timeout():
            return False
        self._lose(turn.side, EndReason.RESIGNATION)
        return True

    def submit_ai_resignation(self, request: SearchRequest) -> bool:
        if not self.is_current_search(request) or self.check_timeout():
            return False
        self._lose(request.side, EndReason.RESIGNATION)
        return True

    def _lose(self, side: str, reason: EndReason) -> None:
        winner = MatchOutcome.WHITE_WIN if side == "black" else MatchOutcome.BLACK_WIN
        self._end_game(MatchResult(winner, reason, side))

    def submit_ai_error(self, request: SearchRequest, message: str) -> bool:
        stopping = self._stopping_search
        if not self.is_current_search(request) and (stopping is None or request != stopping.request):
            return False
        if self.check_timeout():
            return False

        self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.ENGINE_ERROR, request.side, message))
        return True

    @_committing_match_state
    def _apply_move(self, move: Move, *, ai_request: SearchRequest | None = None,
                    ai_accepted: bool = False) -> bool:
        if self.check_timeout():
            return False

        moving_side = self.current_side()
        placement = self.position.phase == "配置"
        request = ai_request or self._active_search

        try:
            accepted = self.position.do_move(move)
        except Exception as exc:
            if not self.check_timeout():
                self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERNAL_ERROR, moving_side, str(exc)))
            return False
        if not accepted:
            if not self.check_timeout():
                if self.state == GameState.WAIT_AI_MOVE:
                    self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERNAL_ERROR,
                                               moving_side, "受理済みのAI着手を確定できませんでした。"))
                elif self._active_search is not None:
                    self._lose(moving_side, EndReason.ILLEGAL_MOVE)
                else:
                    self._set_status("不正な手です。")
            return False

        self._active_search = None
        self._ai_move_due_at = None
        clock_snapshot = None
        clock_result = None
        if self.match_clock is not None:
            clock_snapshot = self.match_clock.snapshot_remaining()
            clock_result = self.match_clock.finish_turn(moving_side)

        if clock_result is not None and clock_result.timed_out:
            # 合法手判定中に期限を迎えた場合も、着手を確定しない。
            self.position.undo_move()
            self._finish_timeout(moving_side)
            return False

        if not ai_accepted:
            self._trace_ai(request, LogKind.ACCEPTED, move)
        self._trace_ai(request, LogKind.COMMITTED, move)
        if request is not None:
            self.search_info.commit(request, move, len(self.position.move_history))
        self._clock_history.append(clock_snapshot)
        if placement:
            if self._implicit_start and self.started_at is None:
                self.started_at = datetime.now().replace(microsecond=0)
            if self.position.phase == "対局":
                self.battle_start = BattleStart.capture(self.position)
        if self.position.phase == "対局":
            if self.repetition_history:
                previous = self.repetition_history.mutual_entry_plies
                plies = None
                if is_mutual_entry(self.position):
                    plies = 0 if previous is None else previous + 1
                self.repetition_history.append(RepetitionEntry(
                    len(self.position.move_history), self.position.repetition_key(),
                    moving_side, self.position.is_in_check(), mutual_entry_plies=plies,
                ))
            else:
                self._seed_repetition_history()
        if self.on_move_played is not None:
            self.on_move_played(moving_side, move)

        self._notify_position()

        self.state = GameState.READY
        self.start_current_turn()
        return True
    
    def _side_label(self, side: str) -> str:
        return "先手" if side == "black" else "後手"

    def _seed_repetition_history(self) -> None:
        if self.position.phase == "対局" and not self.repetition_history:
            self.repetition_history.append(RepetitionEntry(
                len(self.position.move_history), self.position.repetition_key(),
                mutual_entry_plies=0 if is_mutual_entry(self.position) else None,
            ))
        
    def undo_move(self) -> bool:
        return self.undo_moves(1) > 0


    def undo_moves(self, count: int, *, defer_start: bool = False) -> int:
        if self.state == GameState.PREPARING or self.is_paused:
            return 0

        if self.state == GameState.WAIT_AI:
            self._set_status("AI思考中は待ったできません。")
            return 0

        if self.state == GameState.WAIT_AI_MOVE:
            self._set_status("AIの着手反映待機中は待ったできません。")
            return 0

        if count <= 0:
            return 0

        return self._undo_moves(count, defer_start=defer_start)

    @_committing_match_state
    def _undo_moves(self, count: int, *, defer_start: bool) -> int:
        undone_count = 0
        was_ended = self.is_ended()
        if was_ended and len(self.position.get_move_history()) < count:
            return 0
        oldest_snapshot = None

        for _ in range(count):
            if not self.position.undo_move():
                break

            undone_count += 1
            if self._clock_history:
                clock_snapshot = self._clock_history.pop()
                if clock_snapshot is not None:
                    oldest_snapshot = clock_snapshot

        if undone_count <= 0:
            self._set_status("これ以上戻せません。")
            return 0

        self._undo_generation += 1

        self.repetition_history.truncate(len(self.position.move_history))
        if self.position.phase == "配置":
            self.battle_start = None
        self._seed_repetition_history()
        self._active_search = None
        if self.match_clock is not None:
            if oldest_snapshot is None:
                self.match_clock.stop_current_turn()
            else:
                self.match_clock.restore_remaining(oldest_snapshot)
        if was_ended:
            self._match_id += 1
            self.result = None
        self.search_info.undo(self._match_id, len(self.position.move_history))
        self.state = GameState.PREPARING if defer_start else GameState.READY

        self._notify_position()

        if undone_count == 1:
            self._set_status("1手戻しました。")
        else:
            self._set_status(f"{undone_count}手戻しました。")

        if not defer_start:
            self.start_current_turn()
        return undone_count

    def get_position_command(self) -> str:
        history = self.position.get_move_history()
        if not history:
            return "position startpos"

        moves = " ".join(move.to_usi() for move in history)
        return f"position startpos moves {moves}"

    @_committing_match_state
    def _end_game(self, result: MatchResult) -> None:
        if self.is_ended():
            return

        previous_state = self.state
        active_search = self._active_search
        pending = self._pending_ai_move
        self.result = result
        self._active_search = None
        self.state = GameState.ENDED
        self._clear_pause()
        self._discard_pending_ai_move()
        if self.match_clock is not None:
            self.match_clock.stop_current_turn()
        self.search_info.end(result.reason.value)
        if active_search is not None:
            kind = LogKind.ERROR if result.reason in (EndReason.ENGINE_ERROR, EndReason.INTERNAL_ERROR) else LogKind.ENDED
            self._trace_ai(active_search, kind, result.reason.value)
        elif pending is not None and result.reason in (EndReason.ENGINE_ERROR, EndReason.INTERNAL_ERROR):
            self._trace_ai(pending.request, LogKind.ERROR, result.reason.value)
        if self._on_end_committed is not None:
            try:
                self._on_end_committed(previous_state, result)
            except Exception:
                logging.getLogger(__name__).exception("終局時の棋譜受付に失敗しました。")
        self._set_status(self._result_message(result))

        if self.on_game_over is not None:
            self.on_game_over(result.outcome.value)

    def _adjudicate(self, reason: EndReason, method: Adjudication | None) -> None:
        if method in (Adjudication.BLACK_LOSES, Adjudication.WHITE_LOSES):
            loser = "black" if method == Adjudication.BLACK_LOSES else "white"
            outcome = MatchOutcome.WHITE_WIN if loser == "black" else MatchOutcome.BLACK_WIN
            self._end_game(MatchResult(outcome, reason, loser, adjudication=method))
            return
        legacy_scoring = method is None and reason == EndReason.MUTUAL_ENTRY and self.end_settings.impasse_scoring_enabled
        if method != Adjudication.IMPASSE and not legacy_scoring:
            self._end_game(MatchResult(MatchOutcome.DRAW, reason, adjudication=method))
            return

        threshold = self.end_settings.impasse_threshold
        try:
            decision = adjudicate_impasse(score_impasse(self.position), threshold)
        except InvalidImpassePosition as exc:
            decision = ImpasseDecision(threshold, invalid_reason=str(exc))
        except Exception as exc:
            self._end_game(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERNAL_ERROR,
                                       detail=f"持将棋の採点: {exc}"))
            return

        outcome = MatchOutcome.DRAW
        if decision.invalid_reason is not None:
            outcome = MatchOutcome.NO_OUTCOME
        elif decision.loser is not None:
            outcome = MatchOutcome.WHITE_WIN if decision.loser == "black" else MatchOutcome.BLACK_WIN
        self._end_game(MatchResult(outcome, reason, decision.loser, impasse=decision,
                                   adjudication=method))

    def _result_message(self, result: MatchResult) -> str:
        side = self._side_label(result.side) if result.side is not None else ""
        if result.reason == EndReason.INTERRUPTED:
            return result.detail
        if result.reason == EndReason.ENGINE_ERROR:
            return f"{side} AIエラー: {result.detail}"
        if result.reason == EndReason.INTERNAL_ERROR:
            return f"{side} 内部処理エラー: {result.detail}"
        if result.reason == EndReason.NO_LEGAL_MOVE:
            return f"{side}に合法手がなく、王手されていないため裁定不能です。"
        if result.reason == EndReason.MUTUAL_PERPETUAL_CHECK:
            return "双方が連続王手のため、千日手の勝敗は裁定不能です。"
        if result.reason in (EndReason.REPETITION, EndReason.MUTUAL_ENTRY):
            label = "千日手" if result.reason == EndReason.REPETITION else "相入玉"
            if result.impasse is None:
                if result.outcome == MatchOutcome.DRAW:
                    return f"{label}。引き分けです。"
                return f"{label}。{side}負け。{self._side_label(result.outcome.value)}の勝ちです。"
            decision = result.impasse
            if decision.invalid_reason is not None:
                return f"{label}。持将棋の裁定不能: {decision.invalid_reason}"
            points = decision.points
            score = f"{label}。持将棋（先手{points.black}点・後手{points.white}点、基準{decision.threshold}点）。"
            if result.outcome == MatchOutcome.DRAW:
                return score + "引き分けです。"
            return score + f"{self._side_label(result.outcome.value)}の勝ちです。"
        if result.outcome == MatchOutcome.DRAW:
            return "引き分けです。"
        winner = self._side_label(result.outcome.value)
        if result.reason == EndReason.TIMEOUT:
            return f"{side} 時間切れ。{winner} の勝ちです。"
        reason = {
            EndReason.RESIGNATION: f"{side} 投了。",
            EndReason.ILLEGAL_MOVE: f"{side} 不正な手です。反則負け。",
            EndReason.PERPETUAL_CHECK: f"{side} 連続王手の千日手。反則負け。",
        }.get(result.reason, "")
        return f"{reason}{winner}の勝ちです。"

    def _notify_position(self) -> None:
        if self.on_position_changed is not None:
            self.on_position_changed(self.position)

    def _set_status(self, text: str) -> None:
        if self.on_status_changed is not None:
            self.on_status_changed(text)

    def set_match_clock(self, match_clock: MatchClock | None) -> None:
        self.match_clock = match_clock

    def is_ended(self) -> bool:
        return self.state == GameState.ENDED

    def check_timeout(self) -> bool:
        if self.state not in (GameState.WAIT_HUMAN, GameState.WAIT_AI) or self.match_clock is None:
            return False

        elapsed = None
        if self._active_search is not None and self._pending_elapsed_ms is not None:
            elapsed = self._pending_elapsed_ms(self._active_search)
        if not self.match_clock.is_current_turn_timeout(elapsed_ms=elapsed):
            return False

        self._finish_timeout(self.match_clock.current_side or self.current_side())
        return True

    def _finish_timeout(self, loser: str) -> None:
        if self.match_clock is not None:
            self.match_clock.mark_timeout(loser)
        self._lose(loser, EndReason.TIMEOUT)
