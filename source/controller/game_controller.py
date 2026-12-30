from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from threading import Event
from uuid import uuid4
from weakref import WeakMethod

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal, Slot

from source.core import rules
from source.core.move import Move
from source.core.position import Position
from source.controller.match_controller import (
    EndReason, GameState, HumanTurn, MatchController, MatchResult, SearchRequest, SearchStop, validate_ai_move_min_ms,
)
from source.controller.match_clock import MatchClock
from source.controller.end_settings import Adjudication, EndSettings
from source.controller.game_result import GameResult, InterruptionOrigin
from source.controller.match_search_info import EvaluationHistory, MatchSearchSnapshot, WinRateHistory
from source.controller.rematch import FinishedMatch, RematchRequest, freeze_settings, swap_player_settings
from source.debug_log import PAUSE_EVENT_LABELS, DebugLogInbox, LogContext, LogEngine, LogKind, LogSeat
from source.engine.ai_worker import AIWorker, EngineSearch
from source.engine.usi_transport import SearchKey, new_generation
from source.engine.experimental_wdl import (
    EXPERIMENTAL_CONDITIONS, REFERENCE_CONDITIONS, ExperimentalWDLCheck, ExperimentalWDLManifest, ReferenceWDLPreset,
)
from source.engine.search_info import SearchEngine
from source.engine.search_limits import (
    SEARCH_MODE_LABELS,
    SearchMode,
    SearchSettings,
    build_search_limits,
    effective_search_settings,
    validate_search_settings,
)
from source.engine.usi_parser import USIIdentity
from source.kifu.autosave import AutosaveEvent, AutosaveSettings
from source.kifu.ki2_diagnostics import Ki2SaveDiagnostic, Ki2SaveError, Ki2SaveErrorKind
from source.kifu.ki2_syntax import MAX_PLIES
from source.kifu.ki2_writer import Ki2OutputFormat
from source.kifu.live_record import (
    CapturedGameRecord, CapturedPlacementRecord, capture_live_match_record, capture_live_record,
)


class GameController:
    def __init__(
        self,
        board_widget,
        move_list_widget=None,
        status_callback: Callable[[str], None] | None = None,
        turn_callback: Callable[[str], None] | None = None,
        phase_callback: Callable[[str], None] | None = None,
        hands_callback: Callable[[dict[str, dict[str, int]]], None] | None = None,
        hand_selection_callback: Callable[[str | None, str | None], None] | None = None,
        promotion_request_callback: Callable[[str], None] | None = None,
        promotion_clear_callback: Callable[[], None] | None = None,
        debug_log_callback: Callable[[str], None] | None = None,
        confirm_rematch: Callable[[str, Adjudication], bool | None] | None = None,
        turn_side_callback: Callable[[str], None] | None = None,
        on_autosave: Callable[[AutosaveEvent], None] | None = None,
        autosave_backlogged: Callable[[], bool] | None = None,
        on_game_result: Callable[[GameResult], None] | None = None,
        debug_log: DebugLogInbox | None = None,
    ) -> None:
        self._board_widget = board_widget
        self._move_list_widget = move_list_widget
        self._status_callback = status_callback
        self._turn_callback = turn_callback
        self._turn_side_callback = turn_side_callback
        self._phase_callback = phase_callback
        self._hands_callback = hands_callback
        self._hand_selection_callback = hand_selection_callback
        self._promotion_request_callback = promotion_request_callback
        self._promotion_clear_callback = promotion_clear_callback
        self._debug_log_callback = debug_log_callback
        self._structured_log = debug_log
        self._match_settings: dict[str, object] | None = None
        self.match_clock: MatchClock | None = None
        self._engines: dict[str, AIPlayer] = {}
        self._awaiting_ready: set[AIPlayer] = set()
        self._experimental_manifest: ExperimentalWDLManifest | None = None
        self._reference_preset: ReferenceWDLPreset | None = None
        self._experimental_check: ExperimentalWDLCheck | None = None
        self._experimental_reason = ""
        self._after_reap: Callable[[], None] | None = None
        self._confirm_rematch = confirm_rematch
        self._pending_rematch: RematchRequest | None = None
        self._scheduled_rematch: RematchRequest | None = None
        self._held_rematch: RematchRequest | None = None
        self._rematch_offered_match_id: int | None = None
        self._series_id = 0
        self._series_game = 0
        self._autosave = AutosaveSettings()
        self._on_autosave = on_autosave
        self._autosave_backlogged = autosave_backlogged
        self._on_game_result = on_game_result
        self._game_result: GameResult | None = None
        self._terminal_capture: AutosaveEvent | None = None
        self._automatic_restarts = 0
        self._finished_matches: list[FinishedMatch] = []
        self._closing = False
        self._status_text = ""
        self._status_before_reap: str | None = None
        self._gui_thread = QThread.currentThread()
        self._switching_match = False
        self._replay_active = False
        self._selection_revision = 0
        self._ai_move_timer: QTimer | None = None

        self.match_controller = MatchController(
            on_position_changed=self._refresh_view,
            on_move_played=self._add_move_to_list,
            on_status_changed=self._set_status,
            on_game_over=self._on_game_over,
            on_end_committed=self._on_end_committed,
            schedule_ai_move=self._schedule_ai_move,
            pending_elapsed_ms=self._pending_elapsed_ms,
            on_ai_log=self._record_ai_event if debug_log is not None else None,
        )

        self.black_player = HumanPlayer("black", self)
        self.white_player = HumanPlayer("white", self)

        self._connect_board_signal()
        self._begin_new_game(None, None, implicit_start=True)

    @property
    def position(self) -> Position:
        return self.match_controller.position

    def search_info_snapshot(self) -> MatchSearchSnapshot:
        return self.match_controller.search_info.snapshot()

    def evaluation_history(self) -> EvaluationHistory:
        return self.match_controller.search_info.history()

    def win_rate_history(self) -> WinRateHistory:
        return self.match_controller.search_info.win_rate_history()

    @property
    def search_view_identity(self) -> tuple[int, int]:
        return self._series_id, self._series_game

    @property
    def finished_matches(self) -> tuple[FinishedMatch, ...]:
        return tuple(self._finished_matches)

    @property
    def rematch_pending(self) -> bool:
        return self._pending_rematch is not None

    @property
    def rematch_held_for_autosave(self) -> bool:
        return self._held_rematch is not None and self._pending_rematch is self._held_rematch

    @property
    def autosave_settings(self) -> AutosaveSettings:
        return self._autosave

    def can_autosave_interruption(self) -> bool:
        match = self.match_controller
        return (not self._replay_active and not match.is_ended()
                and self._autosave_exclusion(match.state, EndReason.INTERRUPTED) is None)

    def _autosave_exclusion(self, state: GameState, reason: EndReason) -> str | None:
        match = self.match_controller
        if not self._autosave.enabled:
            return "自動保存は無効"
        if state is GameState.PREPARING or not match.started_explicitly:
            return "対局の準備が完了していない"
        if reason is EndReason.INTERRUPTED and not self._autosave.interrupted:
            return "中断局の保存が無効"
        if self.position.phase == "配置":
            if self._autosave.format is Ki2OutputFormat.BASIC:
                return "基本KI2は配置完了局のみ"
            if match.placement_origin_id is None:
                return "配置手順を取得できない"
        return None

    @property
    def replay_identity(self) -> tuple[int, int, int, int]:
        match = self.match_controller
        return match.match_id, self._series_id, match.revision, self._selection_revision

    def replay_unavailable(self, *, current_match: bool = False) -> str | None:
        match = self.match_controller
        clock = self.match_clock
        if (self._closing or self._switching_match or match.capture_busy
                or match.state is GameState.PREPARING or self._after_reap is not None):
            return "対局状態の更新完了後に棋譜を閲覧してください。"
        if self._pending_rematch is not None or self._scheduled_rematch is not None:
            return "指し直しの処理中は棋譜を閲覧できません。"
        if match.is_paused:
            return "対局の終了後に棋譜を閲覧してください。"
        if match.has_active_search or match.state == GameState.WAIT_AI_MOVE or (clock is not None and (
            clock.current_side is not None or clock.turn_started_at is not None
        )):
            return "対局の終了後に棋譜を閲覧してください。"
        if self._engines or self._awaiting_ready or self._status_before_reap is not None:
            return "AIエンジンの回収完了後に棋譜を閲覧してください。"
        if match.is_ended():
            if current_match and match.position.phase == "配置" and match.placement_origin_id is None:
                return "配置手順を取得できないため、現在局の棋譜を閲覧できません。"
            return None
        if not current_match and match.is_unstarted:
            player = match.current_player()
            if isinstance(player, HumanPlayer) and not player.has_selection:
                return None
        return "対局の終了後に棋譜を閲覧してください。"

    def set_replay_active(self, active: bool) -> None:
        self._replay_active = active

    def restore_live_presentation(self) -> None:
        self._refresh_view(self.position)

    def capture_game_record(self) -> CapturedGameRecord:
        self._check_record_capture(include_placement=False)
        return self._capture_record()

    def capture_match_record(self) -> CapturedGameRecord | CapturedPlacementRecord:
        """Capture the full match with its verified placement history, when available."""
        self._check_record_capture(include_placement=True)
        return self._capture_full_record()

    def _capture_full_record(self) -> CapturedGameRecord | CapturedPlacementRecord:
        if self.position.phase == "対局":
            return self._capture_record(include_placement=True)
        settings = self._match_settings or {}
        return capture_live_match_record(
            self.match_controller, series_id=self._series_id, black_name=settings.get("black_name"),
            white_name=settings.get("white_name"),
        )

    def _check_record_capture(self, *, include_placement: bool) -> None:
        match = self.match_controller
        if QThread.currentThread() != self._gui_thread or self._switching_match or match.capture_busy:
            raise Ki2SaveError(Ki2SaveErrorKind.CAPTURE_BUSY, "capture", "対局状態の更新完了後に局面を取得してください。")
        if match.state == GameState.PREPARING and (include_placement or match.position.phase == "対局"):
            raise Ki2SaveError(Ki2SaveErrorKind.CAPTURE_BUSY, "capture", "対局の準備中です。")

    def _capture_record(self, *, include_placement: bool = False) -> CapturedGameRecord:
        settings = self._match_settings or {}
        return capture_live_record(
            self.match_controller, series_id=self._series_id, black_name=settings.get("black_name"),
            white_name=settings.get("white_name"), include_placement=include_placement,
        )

    @property
    def game_result(self) -> GameResult | None:
        match = self.match_controller
        result = self._game_result
        if (result is not None and not self._closing and result.interruption is not InterruptionOrigin.NEW_GAME
                and match.is_ended() and result.key == (self._series_id, match.match_id)):
            return result
        return None

    def can_show_game_result(self) -> bool:
        return (self.game_result is not None and not self.match_controller.capture_busy
                and not self._switching_match and self._after_reap is None and self._pending_rematch is None
                and self._scheduled_rematch is None)

    def _capture_game_result(self, result: MatchResult, *, autosave_exclusion: str | None) -> GameResult:
        match = self.match_controller
        settings = self._match_settings or {}
        phase = match.position.phase
        plies = len(match.position.move_history)
        placement_plies: int | None = plies
        battle_plies: int | None = 0
        if phase == "対局":
            boundary = match.battle_start
            if boundary is not None and boundary.history_boundary <= plies:
                placement_plies = boundary.history_boundary
                battle_plies = plies - placement_plies
            else:
                placement_plies = battle_plies = None

        interruption = None
        if result.reason == EndReason.INTERRUPTED:
            if self._closing:
                interruption = InterruptionOrigin.APPLICATION_EXIT
            elif self._after_reap is not None:
                interruption = InterruptionOrigin.NEW_GAME
            else:
                interruption = InterruptionOrigin.MANUAL

        return GameResult(
            self._series_id, match.match_id, result,
            str(settings.get("black_name") or ""), str(settings.get("white_name") or ""),
            phase, placement_plies, battle_plies, phase == "対局", self._undo_plies(), interruption,
            auto_display=settings.get("show_game_result", True),
            autosave_enabled=self._autosave.enabled, autosave_eligible=autosave_exclusion is None,
            autosave_exclusion=autosave_exclusion,
        )

    def _on_end_committed(self, previous_state: GameState, result: MatchResult) -> None:
        match = self.match_controller
        if QThread.currentThread() != self._gui_thread:
            raise RuntimeError("終局棋譜は対局を管理するスレッドで取得してください。")
        key = (self._series_id, match.match_id)
        exclusion = self._autosave_exclusion(previous_state, result.reason)
        self._game_result = self._capture_game_result(result, autosave_exclusion=exclusion)
        if self._terminal_capture is not None and self._terminal_capture.key == key:
            return
        save = self._on_autosave is not None and exclusion is None
        archive = result.adjudication is not None and result.adjudication.restarts
        if not save and not archive:
            return
        boundary = match.battle_start
        plies = len(self.position.move_history)
        if self.position.phase == "対局":
            plies = max(0, plies - boundary.history_boundary) if boundary else 0
        ended_at = datetime.now()
        capture = None
        error = None
        try:
            # Keep the existing archive usable even if the KI2 export limit is exceeded.
            if not archive and plies > MAX_PLIES:
                raise Ki2SaveError(Ki2SaveErrorKind.LIMIT, "capture", f"棋譜は最大{MAX_PLIES}手です。", field="plies")
            capture = self._capture_full_record()
        except Ki2SaveError as exc:
            error = exc.diagnostic
        except Exception as exc:
            error = Ki2SaveDiagnostic(Ki2SaveErrorKind.RECORD, "capture", f"棋譜取得エラー（{type(exc).__name__}）")
        terminal = AutosaveEvent(
            key, self._series_game, plies, ended_at, self._autosave, capture, error, self._closing,
        )
        self._terminal_capture = terminal
        if save:
            self._on_autosave(terminal)

    @property
    def save_identity(self) -> tuple[int, int, int]:
        match = self.match_controller
        return match.match_id, self._series_id, match.undo_generation

    def save_unavailable(self) -> str | None:
        match = self.match_controller
        if (self._closing or self._switching_match or match.capture_busy
                or match.state is GameState.PREPARING or self._after_reap is not None):
            return "対局状態の更新完了後に保存をやり直してください。"
        if match.position.phase == "配置" and match.placement_origin_id is None:
            return "配置前局面からの確定履歴を確認できないため、保存できません。"
        return None

    def save_name_parts(self) -> tuple:
        settings = self._match_settings or {}
        return self.match_controller.started_at, settings.get("black_name"), settings.get("white_name")

    def new_game(self, position: Position | None = None) -> None:
        self._request_new_game(self._match_settings, position)

    def new_game_from_settings(
        self, settings: dict[str, object], *, on_accepted: Callable[[], None] | None = None,
        experimental_manifest: ExperimentalWDLManifest | None = None,
        experimental_consent: bool | None = None,
    ) -> None:
        if not isinstance(settings, dict):
            raise ValueError("対局設定は辞書で指定してください。")
        self._request_new_game(settings, None, on_accepted=on_accepted, experimental_manifest=experimental_manifest,
                               experimental_consent=experimental_consent)

    def _request_new_game(
        self, settings: dict[str, object] | None, position: Position | None, *,
        on_accepted: Callable[[], None] | None = None,
        experimental_manifest: ExperimentalWDLManifest | None = None,
        experimental_consent: bool | None = None,
    ) -> None:
        if self._closing or (self._replay_active and on_accepted is None):
            return
        end_settings = EndSettings.from_mapping(settings or {})
        match_clock = None
        if settings is not None:
            settings = settings.copy()
            validate_ai_move_min_ms(settings.get("ai_move_min_ms", 0))
            if type(settings.get("show_game_result", True)) is not bool:
                raise ValueError("終局時の結果表示設定が不正です。")
            if not isinstance(settings.get("autosave", AutosaveSettings()), AutosaveSettings):
                raise ValueError("自動保存設定が不正です。")
            time_mode = str(settings.get("time_mode", "none"))
            for side in ("black", "white"):
                key = f"{side}_search_settings"
                if settings.get(f"{side}_player") != "AI":
                    settings.pop(key, None)
                elif key in settings:
                    try:
                        validate_search_settings(settings[key], time_mode)
                    except ValueError as exc:
                        raise ValueError(f"{self._side_text(side)}の探索設定。{exc}") from exc
            settings = deepcopy(settings)
            match_clock = MatchClock(settings)

        if on_accepted is not None:
            on_accepted()
        if self._closing or self._replay_active:
            return
        self._pending_rematch = None
        self._game_result = None
        self._after_reap = partial(
            self._begin_new_game, settings, position, match_clock=match_clock, end_settings=end_settings,
            experimental_manifest=experimental_manifest, experimental_consent=experimental_consent,
        )
        self.match_controller.interrupt("対局を中断しました。")
        if self._engines:
            self._set_status("AIエンジンを回収中です。回収後に新規対局を開始します。")
        self._continue_after_reap()

    def _begin_new_game(
        self, settings: dict[str, object] | None, position: Position | None, *,
        match_clock: MatchClock | None = None, end_settings: EndSettings = EndSettings(),
        rematch: bool = False, implicit_start: bool = False,
        experimental_manifest: ExperimentalWDLManifest | None = None,
        experimental_consent: bool | None = None,
    ) -> None:
        was_switching = self._switching_match
        self._switching_match = True
        try:
            if not rematch:
                self._series_id += 1
                self._series_game = 0
                self._automatic_restarts = 0
                self._finished_matches.clear()
            self._series_game += 1
            self._terminal_capture = None
            self._game_result = None
            self._held_rematch = None
            self.clear_human_selection()

            if self._move_list_widget is not None and hasattr(self._move_list_widget, "clear_moves"):
                self._move_list_widget.clear_moves()

            self._match_settings = settings
            self._experimental_manifest = experimental_manifest
            self._reference_preset = None
            self._experimental_check = None
            self._experimental_reason = ""
            if experimental_manifest is not None:
                self._experimental_reason = experimental_manifest.match_problem(settings or {}, end_settings)
            self._autosave = (settings or {}).get("autosave", AutosaveSettings())
            self.match_clock = match_clock
            self.match_controller.set_match_clock(self.match_clock)
            self._configure_players()
            self.match_controller.new_game(
                position, defer_start=True, end_settings=end_settings, implicit_start=implicit_start,
                ai_move_min_ms=(settings or {}).get("ai_move_min_ms", 0),
            )
            if experimental_manifest is not None and not self._experimental_reason:
                self._experimental_check = ExperimentalWDLCheck(
                    experimental_manifest, self.match_controller.undo_generation,
                    allow_output=(experimental_consent if experimental_consent is not None
                                  else experimental_manifest.reference is None),
                )
            if self._experimental_check is None:
                self._start_engines()
            else:
                self._start_engines(experimental_check=self._experimental_check)
        finally:
            self._switching_match = was_switching

    def _configure_players(self) -> None:
        settings = self._match_settings or {}
        self.black_player = self._create_player(
            side="black",
            player_type=str(settings.get("black_player", "Human")),
            engine_path=str(settings.get("black_engine_path", "")),
            search_settings=settings.get("black_search_settings"),
        )

        self.white_player = self._create_player(
            side="white",
            player_type=str(settings.get("white_player", "Human")),
            engine_path=str(settings.get("white_engine_path", "")),
            search_settings=settings.get("white_search_settings"),
        )

        self.match_controller.setup_players(
            self.black_player,
            self.white_player,
        )

    def _create_player(self, side: str, player_type: str, engine_path: str, search_settings: object):
        if player_type == "AI":
            assert search_settings is None or isinstance(search_settings, SearchSettings)
            return AIPlayer(
                side=side,
                engine_path=engine_path,
                debug_log_callback=(self._debug_log if self._structured_log is None
                                    or self._debug_log_callback is not None else None),
                search_settings=search_settings,
                series_id=self._series_id,
                reference_preset=self._reference_preset,
            )
        return HumanPlayer(side, self)

    def experimental_wdl_status(self) -> tuple[str, str]:
        if self._experimental_manifest is None:
            return "", ""
        reason, check = self._experimental_reason, self._experimental_check
        status = "試験的WDL｜両AIの適用条件を照合中"
        if check is not None:
            if check.approved is False:
                reason = check.reason
            elif check.approved and check.undo_generation != self.match_controller.undo_generation:
                reason = "待った後の探索は照合時の継続条件から外れます。"
            elif check.revoked.is_set():
                reason = "探索を中断したため、連続探索条件から外れます。"
            elif check.approved:
                status = ("試験的WDL｜配置5〜12手目の参考値" if check.allow_output
                          else "配布プリセット｜試験的WDLの要求はOFF")
        if reason:
            status = f"試験的WDL無効｜{reason}"
        conditions = REFERENCE_CONDITIONS if self._experimental_manifest.reference else EXPERIMENTAL_CONDITIONS
        return status, f"{conditions}\n\n{self._experimental_manifest.source.accuracy}"

    def _start_engines(self, *, experimental_check: ExperimentalWDLCheck | None = None) -> None:
        players = tuple(
            player for player in (self.black_player, self.white_player)
            if isinstance(player, AIPlayer)
        )
        self._record_system("対局準備")
        if not players:
            self._record_system("対局準備完了")
            self.match_controller.complete_preparation()
            return

        self._set_status("AIエンジンを準備中です。")
        for player in players:
            if not player.engine_path:
                self.match_controller.engine_failed(player.side, "AIエンジンのパスが設定されていません。")
                return

        self._engines = {player.side: player for player in players}
        # 最初の ready を処理する前に、先後の待ち合わせ対象を確定する。
        self._awaiting_ready = set(players)
        for player in players:
            self._connect_player(player)
        for player in players:
            if self._structured_log is not None:
                player.set_structured_log(self._structured_log, LogContext(
                    seat=LogSeat(player.side), series_id=self._series_id,
                    match_id=self.match_controller.match_id, ai_seats=tuple(LogSeat(p.side) for p in players),
                ))
            if experimental_check is None:
                player.start_engine()
            else:
                player.start_engine(experimental_check=experimental_check)

    def _connect_player(self, player: AIPlayer) -> None:
        # PySide6 6.11 retains a weak callback for each bound method on this
        # non-QObject controller even after the player is destroyed. Let the
        # sender own plain functions that only weakly reference the receiver.
        def forward(callback: Callable) -> Callable:
            receiver = WeakMethod(callback)

            def notify(*args) -> None:
                if (slot := receiver()) is not None:
                    slot(*args)

            return notify

        player.ready.connect(forward(self._on_engine_ready))
        player.failed.connect(forward(self._on_engine_failure))
        player.pause_completed.connect(forward(self._on_engine_pause_completed))
        player.idle.connect(forward(self._on_engine_idle))

    def _on_engine_ready(self, player: AIPlayer) -> None:
        if (player not in self._awaiting_ready or self._engines.get(player.side) is not player
                or player.engine_match_id != self.match_controller.match_id):
            return
        self._awaiting_ready.remove(player)
        if not self._awaiting_ready:
            check = self._experimental_check
            if check is not None and check.approved and check.manifest.reference is not None:
                self._reference_preset = preset = check.manifest.reference
                self.match_controller.use_reference_continuation(preset.prefix, preset.censor_at)
                for engine in self._engines.values():
                    engine.reference_preset = preset
            self._record_system("対局準備完了")
            self.match_controller.complete_preparation()

    def _on_engine_failure(self, player: AIPlayer, request: SearchRequest | None, message: str) -> None:
        match = self.match_controller
        if (self._engines.get(player.side) is not player or player.engine_match_id != match.match_id
                or match.is_ended()):
            return
        stop = match.stopping_search
        if stop is not None and stop.request.side == player.side and request in (None, stop.request):
            self._record_ai_event(stop.request, LogKind.PAUSE_FAILED, message)
        elif request is None and match.is_paused:
            self._record_system(f"{self._side_text(player.side)}のエンジン異常: {message}", kind=LogKind.ERROR)
        if request is None:
            match.engine_failed(player.side, message)
        else:
            match.submit_ai_error(request, message)

    def _on_engine_pause_completed(self, player: AIPlayer, stop: SearchStop) -> None:
        match = self.match_controller
        if (not self._closing and self._engines.get(stop.request.side) is player
                and player.engine_match_id == stop.request.match_id == match.match_id):
            if match.complete_pause(stop):
                self._record_ai_event(stop.request, LogKind.PAUSE_COMPLETED, "エンジンの停止を確認しました。")

    def _schedule_ai_move(self, delay_ms: int, on_due: Callable[[], None]) -> Callable[[], None]:
        if self._ai_move_timer is None:
            parent = self._board_widget if isinstance(self._board_widget, QObject) else None
            self._ai_move_timer = QTimer(parent)
            self._ai_move_timer.setSingleShot(True)
            self._ai_move_timer.setTimerType(Qt.TimerType.PreciseTimer)
        timer = self._ai_move_timer
        connection = timer.timeout.connect(on_due)
        timer.start(delay_ms)

        def cancel() -> None:
            timer.stop()
            QObject.disconnect(connection)

        return cancel

    def _on_game_over(self, result: str | None) -> None:
        match = self.match_controller
        method = match.result.adjudication if match.result is not None else None
        if (method is not None and method.restarts and not self._closing
                and self._after_reap is None and self._rematch_offered_match_id != match._match_id):
            self._rematch_offered_match_id = match._match_id
            self._pending_rematch = RematchRequest(self._series_id, match._match_id, method)
        self._awaiting_ready.clear()
        self.clear_human_selection()
        self._record_system(self._status_text, kind=LogKind.MATCH_END)
        if self._match_settings is not None:
            self._debug_log(f"[対局終了] {self._status_text}")
        if self._engines:
            self._status_before_reap = self._status_text
            self._set_status(f"{self._status_text} AIエンジンを回収中です。")
            for player in self._engines.values():
                player.shutdown(result)
        elif self._pending_rematch is not None:
            self._set_status(self._status_text)
        self._schedule_rematch()
        if self._on_game_result is not None and self._game_result is not None:
            self._on_game_result(self._game_result)

    def _on_engine_idle(self, player: AIPlayer) -> None:
        if self._engines.get(player.side) is player:
            del self._engines[player.side]
            # 旧プレイヤーは回収タイマーのスロットを抜けてから置き換える。
            QTimer.singleShot(0, self._continue_after_reap)

    def _continue_after_reap(self) -> None:
        if self._engines or self._closing or self._replay_active:
            return
        action, self._after_reap = self._after_reap, None
        status, self._status_before_reap = self._status_before_reap, None
        if action is not None:
            action()
        elif status is not None:
            self._set_status(status)
        self._schedule_rematch()

    def _schedule_rematch(self) -> None:
        request = self._pending_rematch
        if (self._closing or self._engines or self._after_reap is not None or request is None
                or request is self._scheduled_rematch or request is self._held_rematch):
            return
        self._scheduled_rematch = request
        QTimer.singleShot(0, partial(self._process_rematch, request))

    def _can_start_rematch(self, request: RematchRequest) -> bool:
        return (not self._closing and not self._replay_active and not self._engines and self._after_reap is None
                and self._pending_rematch is request and request.series_id == self._series_id
                and request.match_id == self.match_controller._match_id
                and self.match_controller.is_ended())

    def _process_rematch(self, request: RematchRequest) -> None:
        if self._scheduled_rematch is not request:
            return
        try:
            if not self._can_start_rematch(request):
                return
            end = self.match_controller.end_settings
            if end.automatic_restart and self._automatic_restarts >= end.restart_limit:
                self._cancel_rematch("自動指し直しの上限に達しました。")
                return
            if (end.automatic_restart and self._autosave.enabled
                    and self._autosave_backlogged and self._autosave_backlogged()):
                self._hold_rematch(request)
                return
            if not end.automatic_restart:
                confirm = self._confirm_rematch
                accepted = confirm(self._status_text, request.method) if confirm else False
                if not self._can_start_rematch(request):
                    return
                if accepted is None:
                    self._hold_rematch(request)
                    # A save may have completed while the capacity warning was open.
                    QTimer.singleShot(0, self.resume_autosave_rematch)
                    return
                if not accepted:
                    self._cancel_rematch()
                    return
            if self._can_start_rematch(request):
                self._start_rematch(request)
        finally:
            if self._scheduled_rematch is request:
                self._scheduled_rematch = None

    def _hold_rematch(self, request: RematchRequest) -> None:
        self._held_rematch = request
        result = self.match_controller._result_message(self.match_controller.result)
        self._set_status(f"{result} 棋譜保存待ちのため指し直しを保留しています。")

    def resume_autosave_rematch(self) -> None:
        if (self.rematch_held_for_autosave and self._autosave_backlogged
                and not self._autosave_backlogged()):
            self._held_rematch = None
            self._set_status(self.match_controller._result_message(self.match_controller.result))
            self._schedule_rematch()

    def _cancel_rematch(self, message: str = "指し直しを取り消しました。") -> None:
        self._pending_rematch = None
        match = self.match_controller
        status = f"{match._result_message(match.result)} {message}"
        if self._engines:
            self._status_before_reap = status
        self._set_status(status)

    def _start_rematch(self, request: RematchRequest) -> None:
        match = self.match_controller
        settings = self._match_settings or {}
        next_settings = swap_player_settings(settings) if request.method == Adjudication.SWAP else settings.copy()
        next_clock = MatchClock(next_settings)
        remaining = self.match_clock.snapshot_remaining() if self.match_clock else None
        self._pending_rematch = None
        terminal = self._terminal_capture
        self._finished_matches.append(FinishedMatch(
            self._series_id, match._match_id, freeze_settings(settings), match.end_settings,
            tuple(match.position.move_history), match.result,
            (remaining["black"], remaining["white"]) if remaining is not None else None,
            terminal.captured if terminal and isinstance(terminal.captured, CapturedGameRecord) else None,
            terminal.error if terminal else None,
        ))
        if match.end_settings.automatic_restart:
            self._automatic_restarts += 1
        self._begin_new_game(next_settings, None, match_clock=next_clock,
                             end_settings=match.end_settings, rematch=True)

    def human_turn_to_resign(self) -> HumanTurn | None:
        if self._replay_active or self._closing or self._after_reap is not None:
            return None
        return self.match_controller.human_turn()

    def resign(self, turn: HumanTurn) -> bool:
        if self.human_turn_to_resign() != turn:
            return False
        return self.match_controller.submit_human_resignation(turn)

    def can_interrupt_match(self) -> bool:
        if self._replay_active:
            return False
        if self._pending_rematch is not None:
            return not self._closing
        return (
            self._match_settings is not None
            and not self._closing
            and self._after_reap is None
            and not self.match_controller.is_ended()
        )

    def interrupt_match(self) -> None:
        if self._replay_active:
            return
        if self._pending_rematch is not None and not self._closing:
            self._cancel_rematch()
        elif self.can_interrupt_match():
            self.match_controller.interrupt("対局を中断しました。")

    def _can_change_pause_state(self) -> bool:
        return not (self._replay_active or self._closing or self._switching_match or self._after_reap is not None)

    def can_pause_match(self) -> bool:
        return self._can_change_pause_state() and self.match_controller.can_pause()

    def can_resume_match(self) -> bool:
        match = self.match_controller
        return self._can_change_pause_state() and not match.capture_busy and match.state == GameState.PAUSED

    def pause_match(self) -> bool:
        match = self.match_controller
        if not self.can_pause_match():
            return False
        self._record_system("一時停止要求", kind=LogKind.PAUSE_REQUESTED)
        if not match.pause():
            return False
        self.clear_human_selection()
        if (stop := match.stopping_search) is not None:
            check = self._experimental_check
            if check is not None and check.manifest.reference is not None:
                check.revoked.set()
            self._engines[stop.request.side].pause_search(stop)
        elif match.state is GameState.PAUSED:
            self._record_system("停止完了", kind=LogKind.PAUSE_COMPLETED)
        return True

    def resume_match(self) -> bool:
        if not self.can_resume_match():
            return False
        self._record_system("再開要求", kind=LogKind.RESUME_REQUESTED)
        match = self.match_controller
        resumed = match.resume()
        if resumed and not match.is_ended():
            self._record_system("再開完了", kind=LogKind.RESUME_COMPLETED)
        return resumed

    def handle_square_clicked(self, square: str) -> None:
        if self._replay_active or self.match_controller.state != GameState.WAIT_HUMAN:
            return
        
        player = self.match_controller.current_player()

        if player is None or not player.is_human:
            return

        player.handle_square_clicked(square)

    def select_hand_piece(self, side_or_piece: str, piece: str | None = None) -> None:
        if self._replay_active or self.match_controller.state != GameState.WAIT_HUMAN:
            return

        player = self.match_controller.current_player()

        if player is None or not player.is_human:
            return

        player.select_hand_piece(side_or_piece, piece)

    def handle_promotion_choice(self, promote: bool) -> None:
        if self._replay_active:
            return
        if self.match_controller.state != GameState.WAIT_HUMAN:
            self._clear_promotion_ui()
            return

        player = self.match_controller.current_player()

        if player is None or not player.is_human:
            self._clear_promotion_ui()
            return

        player.handle_promotion_choice(promote)

    def cancel_promotion_choice(self) -> None:
        if self._replay_active or self.match_controller.state != GameState.WAIT_HUMAN:
            return
        player = self.match_controller.current_player()

        if player is None or not player.is_human:
            return

        player.cancel_promotion_choice()

    def _undo_transition_in_progress(self, *, for_display: bool = False) -> bool:
        match = self.match_controller
        return (self._replay_active or self._closing or self._after_reap is not None
                or self._switching_match or (match.capture_busy and not for_display) or match.state == GameState.PREPARING
                or match.is_paused)

    def terminal_undo_unavailable(self) -> str | None:
        if not self.match_controller.is_ended() or self._undo_transition_in_progress():
            return "対局状態の更新が完了してから待ったを行ってください。"
        if len(self.position.move_history) < self._undo_plies():
            return "戻せる自分の手がまだありません。" if self._is_human_vs_ai() else "これ以上戻せません。"
        return None

    def can_undo(self) -> bool:
        """Mirror the input guards without clearing the current selection."""
        match = self.match_controller
        # The status callback also runs inside the commit of the just-played move.
        return (not self._undo_transition_in_progress(for_display=True)
                and match.state not in (GameState.WAIT_AI, GameState.WAIT_AI_MOVE)
                and len(self.position.move_history) >= self._undo_plies())

    @property
    def undo_plies(self) -> int:
        return self._undo_plies()

    def undo_move(self) -> None:
        if self._undo_transition_in_progress():
            return
        self.clear_human_selection()

        undo_count = self._undo_plies()
        if self.match_controller.is_ended():
            if (reason := self.terminal_undo_unavailable()) is not None:
                if not self._engines:
                    self._set_status(reason)
                return
            self._pending_rematch = None
            self._after_reap = partial(self._resume_after_undo, undo_count)
            if self._engines:
                self._set_status("AIエンジンを回収中です。回収後に待ったを適用します。")
            self._continue_after_reap()
            return

        if self._is_human_vs_ai() and len(self.position.move_history) < undo_count:
            self._set_status("戻せる自分の手がまだありません。")
            return

        undone_count = self.match_controller.undo_moves(undo_count)

        if undone_count <= 0:
            return

        self._rebuild_move_list()
        self._record_system(f"待った: {undone_count}手")

    def _resume_after_undo(self, count: int) -> None:
        if undone_count := self.match_controller.undo_moves(count, defer_start=True):
            if self._experimental_manifest is not None:
                self._experimental_check = None
                self._experimental_reason = "終局後の待ったでは試験的WDLを再要求しません。"
            self._game_result = None
            # A resumed match can itself end during preparation.
            if self._terminal_capture and self._terminal_capture.key[1] != self.match_controller.match_id:
                self._terminal_capture = None
            self._rebuild_move_list()
            self._configure_players()
            self._record_system(f"終局後の待った: {undone_count}手")
            self._start_engines()

    def submit_human_move(self, move: Move) -> bool:
        return not self._replay_active and self.match_controller.submit_move(move)

    def clear_human_selection(self) -> None:
        for player in (self.black_player, self.white_player):
            if hasattr(player, "clear_selection"):
                player.clear_selection()

        self._clear_board_selection()
        self._notify_hand_selection(None, None)
        self._clear_promotion_ui()

    def _refresh_view(self, position: Position) -> None:
        if hasattr(self._board_widget, "set_board"):
            self._board_widget.set_board(position.get_board())

        if hasattr(self._board_widget, "set_last_move"):
            last_move = position.move_history[-1] if position.move_history and not self._switching_match else None
            self._board_widget.set_last_move(last_move)

        side = position.get_side_to_move()
        if self._turn_callback is not None:
            self._turn_callback(f"手番: {self._side_text(side)}")

        if self._turn_side_callback is not None:
            self._turn_side_callback(side)

        if self._phase_callback is not None:
            self._phase_callback(f"フェーズ: {position.get_phase()}")

        if self._hands_callback is not None:
            self._hands_callback(position.get_hands())

    def _add_move_to_list(self, side: str, move: Move) -> None:
        if self._move_list_widget is not None and hasattr(self._move_list_widget, "add_move"):
            self._move_list_widget.add_move(side, move.to_usi())
        battle_start = self.match_controller.battle_start
        if battle_start is not None and len(self.position.move_history) == battle_start.history_boundary:
            self._record_system("配置完了", kind=LogKind.PHASE_END)

    def _set_status(self, text: str) -> None:
        self._status_text = text
        if self._status_callback is not None:
            self._status_callback(text)

    def _debug_log(self, text: str) -> None:
        if self._debug_log_callback is not None:
            self._debug_log_callback(text)
        elif self._structured_log is None:
            print(text)

    def _log_context(self) -> LogContext:
        match = self.match_controller
        return LogContext(series_id=self._series_id, match_id=match.match_id, turn_id=match.turn_id,
                          revision=match.revision, undo_generation=match.undo_generation,
                          phase=match.position.phase, confirmed_plies=len(match.position.move_history),
                          ai_seats=tuple(LogSeat(p.side) for p in (self.black_player, self.white_player)
                                         if not p.is_human))

    def _record_system(self, text: str, *, kind: LogKind = LogKind.SYSTEM) -> None:
        if self._structured_log is not None and self._structured_log.enabled:
            context = self._log_context()
            if kind is LogKind.PHASE_END:
                context = replace(context, phase="配置", max_search_phase_ply=context.confirmed_plies)
            elif kind is LogKind.MATCH_END:
                # A search may have targeted one more move than the number already committed.
                if context.phase == "配置":
                    context = replace(context, max_search_phase_ply=context.confirmed_plies + 1)
                elif start := self.match_controller.battle_start:
                    context = replace(context, max_search_phase_ply=context.confirmed_plies - start.history_boundary + 1)
            self._structured_log.post(kind, text, context)

    def _record_ai_event(self, request: SearchRequest, kind: LogKind, value: Move | str) -> None:
        if self._structured_log is None or not self._structured_log.enabled:
            return
        player = self._engines.get(request.side)
        if player is not None:
            player.record_search_event(request, kind, value)

    def _notify_hand_selection(self, side: str | None, piece: str | None) -> None:
        if self._hand_selection_callback is not None:
            self._hand_selection_callback(side, piece)

    def _request_promotion(self, square: str) -> None:
        if self._promotion_request_callback is not None:
            self._promotion_request_callback(square)

    def _clear_promotion_ui(self) -> None:
        if self._promotion_clear_callback is not None:
            self._promotion_clear_callback()

    def _clear_board_selection(self) -> None:
        if hasattr(self._board_widget, "clear_selection"):
            self._board_widget.clear_selection()

    def _set_board_selection(self, square: str | None, targets: list[str]) -> None:
        self._selection_revision += 1
        if hasattr(self._board_widget, "set_selected_square"):
            self._board_widget.set_selected_square(square)

        if hasattr(self._board_widget, "set_legal_target_squares"):
            self._board_widget.set_legal_target_squares(targets)
        elif hasattr(self._board_widget, "set_highlight_squares"):
            self._board_widget.set_highlight_squares(targets)

    def _connect_board_signal(self) -> None:
        if hasattr(self._board_widget, "square_clicked"):
            self._board_widget.square_clicked.connect(self.handle_square_clicked)

    def get_clock_display_text(self) -> str:
        if self.match_clock is None:
            return "先手: --:-- / 後手: --:--"

        return self.match_clock.display_text()

    def drain_ai_turns(self, *, preserve_unstarted: bool = False) -> bool:
        if not self._closing:
            self._closing = True
            self._pending_rematch = None
            self._after_reap = None
            match = self.match_controller
            if not match.is_ended() and not (preserve_unstarted and match.is_unstarted):
                match.interrupt("GUIを終了しています。")
        return bool(self._engines)
    
    def is_ended(self) -> bool:
        return self.match_controller.is_ended()
    
    def _pending_elapsed_ms(self, request: SearchRequest) -> int | None:
        player = self._engines.get(request.side)
        return player.pending_elapsed_ms(request) if player is not None else None

    def check_timeout(self) -> bool:
        if self._replay_active:
            return False
        timed_out = self.match_controller.check_timeout()

        if timed_out:
            self._clear_board_selection()

        return timed_out
    
    def _is_human_vs_ai(self) -> bool:
        black_is_human = getattr(self.black_player, "is_human", False)
        white_is_human = getattr(self.white_player, "is_human", False)

        return black_is_human != white_is_human

    def _undo_plies(self) -> int:
        return 2 if self._is_human_vs_ai() else 1

    def _rebuild_move_list(self) -> None:
        if self._move_list_widget is None:
            return

        if not hasattr(self._move_list_widget, "clear_moves"):
            return

        if not hasattr(self._move_list_widget, "add_move"):
            return

        self._move_list_widget.clear_moves()

        side = "black"

        for move in self.position.get_move_history():
            self._move_list_widget.add_move(side, move.to_usi())
            side = "white" if side == "black" else "black"

    @staticmethod
    def _side_text(side: str) -> str:
        return "先手" if side == "black" else "後手"
    
    def cancel_hand_selection(self, side: str | None = None) -> None:
        if self._replay_active or self.match_controller.state != GameState.WAIT_HUMAN:
            return
        player = self.match_controller.current_player()
        if player is None or not player.is_human:
            return
        if hasattr(player, "cancel_hand_selection"):
            player.cancel_hand_selection(side)
        
class HumanPlayer:
    def __init__(self, side: str, game_controller: GameController) -> None:
        self.side = side
        self.game_controller = game_controller
        self.match_controller: MatchController | None = None

        self._selected_square: str | None = None
        self._selected_hand_side: str | None = None
        self._selected_hand_piece: str | None = None
        self._pending_promotion_moves: dict[bool, Move] | None = None
        self._pending_promotion_square: str | None = None

    @property
    def is_human(self) -> bool:
        return True

    @property
    def has_selection(self) -> bool:
        return (self._selected_square is not None or self._selected_hand_piece is not None
                or self._pending_promotion_moves is not None)

    @property
    def position(self) -> Position:
        return self.match_controller.position

    def set_match_controller(self, controller: MatchController) -> None:
        self.match_controller = controller

    def start_turn(self, position: Position) -> None:
        self.clear_selection()
        self.game_controller._set_status(
            f"{self.game_controller._side_text(self.side)}の手番です。"
        )

    def select_hand_piece(self, side_or_piece: str, piece: str | None = None) -> None:
        if self._pending_promotion_moves is not None:
            return

        if piece is None:
            side = self.position.get_side_to_move()
            piece = side_or_piece
        else:
            side = side_or_piece

        if side != self.position.get_side_to_move():
            self.game_controller._set_status("現在の手番の持ち駒を選んでください。")
            return

        if self.position.get_hand_count(side, piece) <= 0:
            self.game_controller._set_status(f"{piece} は持っていません。")
            return

        if side == self._selected_hand_side and piece == self._selected_hand_piece:
            self.cancel_hand_selection(side)
            return

        self._selected_square = None
        self._selected_hand_side = side
        self._selected_hand_piece = piece

        legal_squares = self._get_legal_drop_squares(side, piece)

        self.game_controller._set_board_selection(None, legal_squares)
        self.game_controller._notify_hand_selection(side, piece)
        self.game_controller._set_status(f"{piece} を選択しました。")

    def handle_square_clicked(self, square: str) -> None:
        if self.match_controller.is_ended():
            return
        
        if self._pending_promotion_moves is not None:
            self._handle_square_clicked_during_promotion(square)
            return

        phase = self.position.get_phase()
        if self._selected_hand_piece is not None:
            if phase == "対局":
                piece = self.position.get_piece_at(square)
                if piece is not None and self._is_own_piece(piece, self.position.get_side_to_move()):
                    self._select_board_square(square)
                    return
            self._handle_drop_click(square)
            return

        if phase == "配置":
            self.game_controller._set_status("まず持ち駒を選んでください。")
            return

        self._handle_battle_click(square)

    def handle_promotion_choice(self, promote: bool) -> None:
        if self._pending_promotion_moves is None:
            self.game_controller._clear_promotion_ui()
            return

        move = self._pending_promotion_moves[promote]

        self.clear_selection()
        self.game_controller._clear_promotion_ui()
        self.game_controller._clear_board_selection()
        self.game_controller._notify_hand_selection(None, None)

        success = self.game_controller.submit_human_move(move)
        if not success:
            self.game_controller._set_status("成りの手を指せませんでした。")

    def cancel_promotion_choice(self) -> None:
        self._pending_promotion_moves = None
        self._pending_promotion_square = None
        self.game_controller._clear_promotion_ui()

    def clear_selection(self) -> None:
        self._selected_square = None
        self._selected_hand_side = None
        self._selected_hand_piece = None
        self._pending_promotion_moves = None
        self._pending_promotion_square = None

    def _handle_drop_click(self, square: str) -> None:
        if self.match_controller.is_ended():
            return
        
        piece = self._selected_hand_piece
        if piece is None:
            return

        move = Move(
            from_square=None,
            to_square=square,
            promote=False,
            drop_piece=piece,
        )

        if not self.position.is_legal_move(move):
            if self.position.get_phase() != "配置":
                side = self.position.get_side_to_move()
                message = rules.get_drop_error_message(self.position, move, side)
                self.game_controller._set_status(message or "そのマスには打てません。")
            else:
                self.game_controller._set_status("そのマスには打てません。")
            return

        self.clear_selection()
        self.game_controller._clear_board_selection()
        self.game_controller._notify_hand_selection(None, None)
        self.game_controller.submit_human_move(move)

    def _handle_battle_click(self, square: str) -> None:
        if self.match_controller.is_ended():
            return
        
        piece = self.position.get_piece_at(square)
        current_side = self.position.get_side_to_move()

        if self._selected_square is None:
            if piece is None:
                self.game_controller._set_status("駒のあるマスを選んでください。")
                return

            if not self._is_own_piece(piece, current_side):
                self.game_controller._set_status("自分の駒を選んでください。")
                return

            self._select_board_square(square)
            return

        if square == self._selected_square:
            self.clear_selection()
            self.game_controller._clear_board_selection()
            return

        if piece is not None and self._is_own_piece(piece, current_side):
            self._select_board_square(square)
            return

        result = self._resolve_move_choice(self._selected_square, square)

        if result is None:
            self.game_controller._set_status("そのマスには移動できません。")
            return

        if isinstance(result, Move):
            self.clear_selection()
            self.game_controller._clear_board_selection()
            self.game_controller.submit_human_move(result)
            return

        normal_move, promote_move = result
        self._pending_promotion_moves = {
            False: normal_move,
            True: promote_move,
        }
        self._pending_promotion_square = square
        self.game_controller._request_promotion(square)

    def _handle_square_clicked_during_promotion(self, square: str) -> None:
        if self.match_controller.is_ended():
            return
        
        self.cancel_promotion_choice()
        self.handle_square_clicked(square)

    def _select_board_square(self, square: str) -> None:
        self._selected_square = square
        self._selected_hand_side = None
        self._selected_hand_piece = None

        legal_moves = self.position.get_legal_moves_from(square)
        targets = []

        for move in legal_moves:
            if move.to_square not in targets:
                targets.append(move.to_square)

        self.game_controller._notify_hand_selection(None, None)
        self.game_controller._set_board_selection(square, targets)

    def _resolve_move_choice(self, from_square: str, to_square: str) -> Move | tuple[Move, Move] | None:
        legal_moves = self.position.get_legal_moves_from(from_square)
        candidates = [move for move in legal_moves if move.to_square == to_square]

        if not candidates:
            return None

        promoted = next((move for move in candidates if move.promote), None)
        normal = next((move for move in candidates if not move.promote), None)

        if promoted is not None and normal is not None:
            return normal, promoted

        return promoted or normal

    def _get_legal_drop_squares(self, side: str, piece: str) -> list[str]:
        return self.position.get_legal_drop_squares(piece, side)

    def _is_own_piece(self, piece: str, side: str) -> bool:
        if hasattr(rules, "get_piece_side"):
            return rules.get_piece_side(piece) == side

        body = piece[1:] if piece.startswith("+") else piece
        piece_side = "black" if body.isupper() else "white"
        return piece_side == side
    def cancel_hand_selection(self, side: str | None = None) -> None:
        if self._pending_promotion_moves is not None or self._selected_hand_piece is None:
            return
        if side is not None and side != self._selected_hand_side:
            return

        self._selected_hand_side = None
        self._selected_hand_piece = None

        self.game_controller._clear_board_selection()
        self.game_controller._notify_hand_selection(None, None)
        self.game_controller._set_status("持ち駒の選択を解除しました。")

class AIPlayer(QObject):
    idle = Signal(object)
    ready = Signal(object)
    failed = Signal(object, object, str)
    pause_completed = Signal(object, object)
    _search_requested = Signal(object)
    _pause_requested = Signal(object)
    _shutdown_requested = Signal(object)

    def __init__(
        self,
        side: str,
        engine_path: str,
        debug_log_callback: Callable[[str], None] | None = None,
        *,
        search_settings: SearchSettings | None = None,
        series_id: int | None = None,
        reference_preset: ReferenceWDLPreset | None = None,
    ) -> None:
        super().__init__()
        self.side = side
        self.engine_path = engine_path
        self.debug_log_callback = debug_log_callback
        self.search_settings = search_settings
        self.reference_preset = reference_preset
        self._series_id = series_id
        self._engine_generation = 0
        self._engine_run_id: str | None = None
        self._executable_name = Path(engine_path).name
        self.match_controller: MatchController | None = None

        self._worker: AIWorker | None = None
        # キュー済みの探索も、終了依頼を受けた時点から抑止する。
        self._closing = Event()
        self._submitted_search: tuple[SearchRequest, Event] | None = None
        self.engine_match_id: int | None = None
        self._engine_identity: USIIdentity | None = None
        self._debug_inbox: DebugLogInbox | None = None
        self._engine_context: LogContext | None = None
        self._search_context: LogContext | None = None

    @property
    def is_busy(self) -> bool:
        return self._worker is not None

    @property
    def is_human(self) -> bool:
        return False

    def set_match_controller(self, controller: MatchController) -> None:
        self.match_controller = controller

    def set_structured_log(self, inbox: DebugLogInbox, context: LogContext) -> None:
        self._debug_inbox = inbox
        self._engine_context = context

    def _capture_search_context(self, request: SearchRequest) -> LogContext | None:
        if self._debug_inbox is None or not self._debug_inbox.enabled:
            return None
        match = self.match_controller
        base = self._engine_context
        assert match is not None and base is not None
        confirmed = len(match.position.move_history)
        phase = match.position.phase
        phase_ply = match.phase_ply()
        engine = base.engine
        if engine is not None and self._engine_identity is not None:
            identity = self._engine_identity
            engine = replace(engine, name=identity.name or "", author=identity.author or "",
                             version=identity.version or "")
        return replace(base, engine=engine, search_id=request.search_id, turn_id=match.turn_id,
                       revision=match.revision, undo_generation=match.undo_generation, phase=phase,
                       confirmed_plies=confirmed, target_ply=confirmed + 1, phase_ply=phase_ply,
                       seat_ply=(phase_ply + 1) // 2 if phase_ply is not None else None)

    def record_search_event(self, request: SearchRequest, kind: LogKind, value: Move | str) -> None:
        context = self._search_context
        if (context is None and kind in PAUSE_EVENT_LABELS and self._submitted_search is not None
                and self._submitted_search[0] == request):
            context = self._capture_search_context(request)
        if (context is not None and context.search_id == request.search_id
                and context.match_id == request.match_id and context.seat.value == request.side):
            self._debug_inbox.post(kind, value.to_usi() if isinstance(value, Move) else value, context)

    def start_turn(self, request: SearchRequest) -> None:
        if (self._closing.is_set() or self.match_controller is None
                or not self.match_controller.is_current_search(request)):
            return

        self._search_context = self._capture_search_context(request)
        self.record_search_event(request, LogKind.TURN, "AI手番開始")
        position_command = self.match_controller.get_position_command()
        clock = self.match_controller.match_clock
        settings = self.search_settings
        if self.reference_preset is not None:
            settings = self.reference_preset.search_settings(self.match_controller.position.phase)
        go_command, timeout_ms, fallback_reason = build_search_limits(
            clock, request.side, settings,
            elapsed_ms=clock.elapsed_ms() if clock is not None and clock.turn_resumed else 0,
        )
        if self.match_controller.check_timeout():
            return
        if fallback_reason is not None:
            self.record_search_event(request, LogKind.SYSTEM, fallback_reason)
        mailbox = self.match_controller.open_search_info(
            request, SearchEngine(self._engine_generation, self._engine_identity or USIIdentity(),
                                  self._executable_name, self._engine_run_id), self._series_id,
        )
        cancellation = Event()
        self._submitted_search = request, cancellation
        self._search_requested.emit(EngineSearch(
            request, position_command, go_command=go_command, response_timeout_ms=timeout_ms,
            debug_context=self._search_context, cancellation=cancellation, info_mailbox=mailbox,
        ))
        if fallback_reason is not None and (self._debug_inbox is None or self.debug_log_callback is not None):
            self._on_debug_log(f"[{self.side}] {fallback_reason}")

    def pause_search(self, stop: SearchStop) -> None:
        if self._closing.is_set():
            return
        if self._submitted_search is not None and self._submitted_search[0] == stop.request:
            self._submitted_search[1].set()
        self._pause_requested.emit(stop)

    def start_engine(self, *, experimental_check: ExperimentalWDLCheck | None = None) -> None:
        if self.is_busy or self._closing.is_set():
            return
        match = self.match_controller
        self.engine_match_id = match.match_id if match is not None else None
        self._engine_identity = None
        self._engine_generation = new_generation()
        self._engine_run_id = uuid4().hex
        if self._engine_context is not None:
            self._engine_context = replace(
                self._engine_context, engine=LogEngine(self._engine_generation, self._executable_name),
            )
        legacy = self._debug_inbox is None or self.debug_log_callback is not None
        if legacy or self._debug_inbox.enabled:
            settings = effective_search_settings(match.match_clock if match is not None else None, self.search_settings)
            description = SEARCH_MODE_LABELS[settings.mode]
            if settings.value is not None:
                unit = "ms" if settings.mode == SearchMode.MOVETIME else ""
                description += f" {settings.value}{unit}"
            if self.search_settings is None:
                description += "（設定省略時の既定値）"
            if legacy:
                self._on_debug_log(f"[{self.side}] 探索設定: {description}")
            if self._debug_inbox is not None:
                self._debug_inbox.post(LogKind.ENGINE, f"探索設定: {description}", self._engine_context)
        trial = {} if experimental_check is None else {"experimental_check": experimental_check}
        self._worker = AIWorker(
            side=self.side,
            engine_path=self.engine_path,
            closing_requested=self._closing,
            **trial,
        )
        if self._debug_inbox is not None:
            self._worker.set_debug_log(self._debug_inbox, self._engine_context, legacy=legacy)
        self._search_requested.connect(self._worker.search)
        self._pause_requested.connect(self._worker.pause_search)
        self._shutdown_requested.connect(self._worker.shutdown)

        if legacy:
            self._worker.debug_log.connect(self._on_debug_log)
        self._worker.identity_ready.connect(self._on_identity_ready)
        self._worker.ready.connect(self._on_ready)
        self._worker.move_ready.connect(self._on_move_ready)
        self._worker.resigned.connect(self._on_resigned)
        self._worker.pause_completed.connect(self._on_pause_completed)
        self._worker.error.connect(self._on_error)
        self._worker.search_rejected.connect(self._on_error)

        self._worker.finished.connect(self._engine_finished)
        self._worker.start_match(self._engine_generation)

    def shutdown(self, winner: str | None = None) -> None:
        if self._closing.is_set():
            return
        self._closing.set()
        outcome = winner
        if winner in ("black", "white"):
            outcome = "win" if winner == self.side else "lose"
        self._shutdown_requested.emit(outcome)

    @Slot()
    def _engine_finished(self) -> None:
        worker = self.sender()
        if worker is not self._worker:
            return
        worker.deleteLater()
        self._worker = None
        self._submitted_search = None
        self.idle.emit(self)

    @Slot(str)
    def _on_debug_log(self, text: str) -> None:
        if self.debug_log_callback is not None:
            self.debug_log_callback(text)
        else:
            print(text)

    @Slot(int)
    def _on_ready(self, _pid: int) -> None:
        if not self._closing.is_set():
            self.ready.emit(self)

    @Slot(object)
    def _on_identity_ready(self, identity: USIIdentity) -> None:
        if (not self._closing.is_set() and self.match_controller is not None
                and self.engine_match_id == self.match_controller.match_id):
            if identity.name is not None or identity.author is not None or identity.version is not None:
                self._engine_identity = identity

    def identity_for_match(self, match_id: int) -> USIIdentity | None:
        return self._engine_identity if self.engine_match_id == match_id else None

    def pending_elapsed_ms(self, request: SearchRequest) -> int | None:
        worker = self._worker
        clock = self.match_controller.match_clock
        if worker is None or clock is None or self._closing.is_set():
            return None
        transport = worker._transport
        event = transport.pending_result(SearchKey(transport.generation, request.match_id, request.search_id))
        return clock.received_elapsed_ms(event.at_ns) if event is not None else None

    def _account_for_delivery(self, request: SearchRequest) -> None:
        worker = self._worker
        match = self.match_controller
        if (worker is not None and worker.result_clock_ns is not None and match.match_clock is not None
                and worker._last_completed_request == request and match.is_current_search(request)):
            match.match_clock.received_elapsed_ms(worker.result_clock_ns, delivered=True)

    @Slot(object, object)
    def _on_move_ready(self, request: SearchRequest, move: Move) -> None:
        if not self._closing.is_set() and self.match_controller is not None:
            self._account_for_delivery(request)
            self.match_controller.submit_ai_move(request, move)

    @Slot(object)
    def _on_resigned(self, request: SearchRequest) -> None:
        if not self._closing.is_set() and self.match_controller is not None:
            self._account_for_delivery(request)
            self.match_controller.submit_ai_resignation(request)

    @Slot(object)
    def _on_pause_completed(self, stop: SearchStop) -> None:
        if not self._closing.is_set():
            self.pause_completed.emit(self, stop)

    @Slot(object, str)
    def _on_error(self, request: SearchRequest | None, message: str) -> None:
        if not self._closing.is_set():
            self.failed.emit(self, request, message)
