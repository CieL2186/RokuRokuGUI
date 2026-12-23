from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path
from threading import Event
from time import monotonic_ns, perf_counter_ns, time_ns

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from source.core.move import Move
from source.debug_log import DebugLogInbox, LogContext, LogDirection, LogKind
from source.engine.analysis_files import AnalysisFiles, analysis_digest, file_sha256, identify_analysis_files
from source.engine.experimental_wdl import ExperimentalWDLCheck
from source.engine.search_info import CompleteInfoBuffer, SearchInfoAccumulator, SearchMailbox, SearchUpdate
from source.engine.search_limits import FALLBACK_GO_COMMAND, MIN_SEARCH_RESPONSE_TIMEOUT_MS
from source.engine.search_request import AnalysisSearchRequest, SearchRequest, SearchStop
from source.engine.usi_parser import (
    BestMoveKind, BestMoveResponse, MultiPVOption, ResponseKind, USIIdentity, USIParser, USIResponse, USISearchInfo,
    EXPERIMENTAL_NODES, EXPERIMENTAL_WDL_OPTION, WDL_OPTION_NAME, move_from_usi,
)
from source.engine.usi_process import USIProcess


MAX_QT_TIMER_MS = 2_147_483_647
NS_PER_MS = 1_000_000
_SEARCH_INFO_FLUSH_MS = 20
_REPLY_LOG_KINDS = {
    ResponseKind.ID: LogKind.PROTOCOL,
    ResponseKind.USI_OK: LogKind.PROTOCOL,
    ResponseKind.READY_OK: LogKind.PROTOCOL,
    ResponseKind.INFO: LogKind.INFO,
    ResponseKind.BEST_MOVE: LogKind.BESTMOVE,
}


class EngineState(Enum):
    CREATED = auto()
    STARTING = auto()
    WAIT_USI_OK = auto()
    WAIT_EXPERIMENTAL = auto()
    WAIT_READY_OK = auto()
    READY = auto()
    SEARCHING = auto()
    STOPPING = auto()
    AWAITING_SHUTDOWN = auto()
    QUITTING = auto()
    FINISHED = auto()


@dataclass(frozen=True)
class EngineTimeouts:
    startup_ms: int = 10_000
    initialization_ms: int = 60_000
    search_ms: int | None = MIN_SEARCH_RESPONSE_TIMEOUT_MS
    stop_ms: int = 1_000
    quit_ms: int = 1_000


@dataclass(frozen=True)
class EngineSearch:
    request: SearchRequest | AnalysisSearchRequest
    position_command: str
    go_command: str = FALLBACK_GO_COMMAND
    response_timeout_ms: int | None = None
    debug_context: LogContext | None = None
    cancellation: Event | None = None
    info_mailbox: SearchMailbox | None = None

    @property
    def cancelled(self) -> bool:
        return self.cancellation is not None and self.cancellation.is_set()


@dataclass(frozen=True, slots=True)
class AnalysisCapabilities:
    multipv_option: MultiPVOption | None
    candidate_count: int
    files: AnalysisFiles | None = None
    wdl_enabled: bool = False


def _request_identifiers(request: SearchRequest | AnalysisSearchRequest) -> str:
    if isinstance(request, AnalysisSearchRequest):
        return f"session_id={request.session_id}, search_id={request.search_id}"
    return f"match_id={request.match_id}, search_id={request.search_id}"


class AIWorker(QObject):
    ready = Signal(int)
    identity_ready = Signal(object)
    analysis_ready = Signal(int, object, object)
    analysis_finished = Signal(object)
    experimental_checked = Signal(str, str)
    move_ready = Signal(object, object)
    resigned = Signal(object)
    search_stopped = Signal(object)
    pause_completed = Signal(object)
    search_rejected = Signal(object, str)
    info = Signal(object, str)
    error = Signal(object, str)
    debug_log = Signal(str)
    finished = Signal()

    def __init__(
        self,
        side: str,
        engine_path: str,
        *,
        arguments: tuple[str, ...] = (),
        timeouts: EngineTimeouts = EngineTimeouts(),
        closing_requested: Event | None = None,
        analysis_multipv: int | None = None,
        identify_files: bool = False,
        required_files: AnalysisFiles | None = None,
        enable_wdl: bool = True,
        experimental_check: ExperimentalWDLCheck | None = None,
    ) -> None:
        super().__init__()
        self.side = side
        self.engine_path = engine_path
        self.arguments = arguments
        self.timeouts = timeouts
        self.state = EngineState.CREATED
        self._last_completed_request: SearchRequest | AnalysisSearchRequest | None = None
        self._pause_stop: SearchStop | None = None
        self._closing_requested = closing_requested
        self._active_search: EngineSearch | None = None
        self._search_info: SearchInfoAccumulator | None = None
        self._info_buffer = CompleteInfoBuffer()
        self._info_timer: QTimer | None = None
        self._legacy_info_sent = False
        self._resignation_reported = False
        self._closing = False
        self._gameover_result: str | None = None
        self._reported_failure = False
        self._process: USIProcess | None = None
        self._deadline: QTimer | None = None
        self._deadline_ns: int | None = None
        self._identity = USIIdentity()
        self._analysis_multipv = analysis_multipv
        self._multipv_seen = False
        self._multipv_option: MultiPVOption | None = None
        self._wdl_option_seen = False
        self._wdl_option = False
        self._enable_wdl = enable_wdl
        self._experimental_check = experimental_check
        self._experimental_seen = False
        self._experimental_option = False
        self._experimental_enabled = False
        self._last_reference_info: str | None = None
        self._verified_files: AnalysisFiles | None = None
        if experimental_check is not None:
            self.experimental_checked.connect(experimental_check.report)
            experimental_check.resolved.connect(self._experimental_resolved)
        self._analysis_capabilities = AnalysisCapabilities(None, 1)
        self._identify_files = identify_files or experimental_check is not None
        self._required_files = required_files
        self._binary_hash: str | None = None
        self._declared_options: list[str] | None = [] if self._identify_files else None
        self._analysis_moves: frozenset[Move] | None = None
        self._debug_inbox: DebugLogInbox | None = None
        self._debug_context: LogContext | None = None
        self._legacy_debug = analysis_multipv is None

    def set_debug_log(self, inbox: DebugLogInbox, context: LogContext, *, legacy: bool) -> None:
        """Set immutable engine context before moving the worker to its thread."""
        self._debug_inbox = inbox
        self._debug_context = context
        self._legacy_debug = legacy

    @property
    def _records_debug(self) -> bool:
        return self._debug_inbox is not None and self._debug_inbox.enabled

    def _search_debug_context(self) -> LogContext | None:
        if self._active_search is not None:
            return self._active_search.debug_context
        return self._debug_context

    @Slot()
    def start(self) -> None:
        if self.state != EngineState.CREATED:
            return
        if self._closing_requested is not None and self._closing_requested.is_set():
            self._finish()
            return
        self._process = USIProcess(self)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.setTimerType(Qt.TimerType.PreciseTimer)
        self._deadline.timeout.connect(self._on_timeout)
        self._info_timer = QTimer(self)
        self._info_timer.setSingleShot(True)
        self._info_timer.setInterval(_SEARCH_INFO_FLUSH_MS)
        self._info_timer.timeout.connect(self._flush_search_info)

        if self._identify_files:
            self._binary_hash = file_sha256(Path(self.engine_path).absolute(), self._closing_requested)
            if self._closing_requested is not None and self._closing_requested.is_set():
                self._finish()
                return
            required = self._required_files
            if required is not None and (required.executable_sha256 != self._binary_hash
                                         or required.arguments_sha256 != analysis_digest(self.arguments)):
                self._fail("実行ファイルまたは起動条件が保存時のエンジンと一致しません。")
                return

        self._process.started.connect(self._on_started)
        self._process.stdout_line.connect(self._on_stdout)
        self._process.stderr_line.connect(self._on_stderr)
        self._process.oversized_line.connect(self._on_oversized_line)
        self._process.error.connect(self._on_process_error)
        self._process.finished.connect(self._on_process_finished)

        self._transition(EngineState.STARTING, self.timeouts.startup_ms)
        if self._legacy_debug or self._records_debug:
            self._log(f"start: {self.engine_path}")
        try:
            self._process.start(self.engine_path, self.arguments)
        except (OSError, ValueError) as exc:
            self._fail(str(exc))

    @Slot(object)
    def search(self, search: EngineSearch) -> None:
        if self._closing_requested is not None and self._closing_requested.is_set():
            return
        if isinstance(search.request, AnalysisSearchRequest):
            accepted = self._analysis_multipv is not None and search.info_mailbox is not None
        else:
            accepted = self._analysis_multipv is None and search.request.side == self.side
        if self.state != EngineState.READY or not accepted:
            self.search_rejected.emit(search.request, f"探索を受け付けられません: {self.state.name}")
            return
        if search.cancelled:
            self._last_completed_request = search.request
            return

        check = self._experimental_check
        if (self._experimental_enabled and check is not None and check.manifest.reference is not None
                and search.info_mailbox is not None
                and (check.revoked.is_set() or search.info_mailbox.context.undo_generation != check.undo_generation)):
            self._experimental_enabled = False
            if not self._send(f"setoption name {EXPERIMENTAL_WDL_OPTION} value false"):
                return

        self._active_search = search
        self._legacy_info_sent = False
        self._resignation_reported = False
        self._transition(EngineState.SEARCHING)
        if self._records_debug and search.debug_context is not None:
            self._debug_inbox.post(LogKind.SEARCH, "探索開始", search.debug_context)
        if not self._send(search.position_command):
            return
        if self._closing_requested is not None and self._closing_requested.is_set():
            # go はまだ送っていない。キュー済みの shutdown に勝敗通知と終了を任せる。
            self._active_search = None
            self._transition(EngineState.READY)
            if self._records_debug and search.debug_context is not None:
                self._debug_inbox.post(LogKind.CANCELLED, "go 送信前に探索を取り消しました。", search.debug_context)
            return
        if search.cancelled:
            self._complete_search(search.request)
            return
        if search.info_mailbox is not None:
            context = search.info_mailbox.context
            trial = (check.manifest.source if self._experimental_enabled and check is not None
                     and search.go_command == f"go nodes {EXPERIMENTAL_NODES}"
                     and context.undo_generation == check.undo_generation else None)
            self._search_info = SearchInfoAccumulator(
                context, wdl_enabled=self._analysis_capabilities.wdl_enabled, experimental=trial,
                strict_reference=trial is not None and check.manifest.reference is not None,
            )
            if self._analysis_multipv is not None:
                position = search.info_mailbox.context.position.to_position()
                self._analysis_moves = frozenset(position.iter_legal_moves())
                if search.cancelled:
                    self._complete_search(search.request)
                    return
        if not self._send(search.go_command):
            return

        timeout_ms = search.response_timeout_ms
        if timeout_ms is None and self._analysis_multipv is None:
            timeout_ms = self.timeouts.search_ms
        if timeout_ms is not None:
            self._start_deadline(timeout_ms)
            if self._legacy_debug or self._records_debug:
                self._log(
                    f"探索応答期限: go 送信から {timeout_ms} ms "
                    f"({_request_identifiers(search.request)})"
                )

    def _start_deadline(self, timeout_ms: int, *, started_ns: int | None = None) -> None:
        now_ns = monotonic_ns()
        start = now_ns if started_ns is None else started_ns
        self._deadline_ns = start + timeout_ms * NS_PER_MS
        self._arm_deadline(max(0, self._deadline_ns - now_ns))

    def _arm_deadline(self, remaining_ns: int) -> None:
        if self._deadline is not None:
            remaining_ms = (remaining_ns + NS_PER_MS - 1) // NS_PER_MS
            self._deadline.start(min(remaining_ms, MAX_QT_TIMER_MS))

    @Slot()
    def stop_search(self) -> None:
        if self.state != EngineState.SEARCHING:
            return
        self._transition(EngineState.STOPPING)
        self._send("stop", timeout_ms=self.timeouts.stop_ms)

    @Slot(object)
    def pause_search(self, stop: SearchStop) -> None:
        if self._closing or self._reported_failure or (
            self._closing_requested is not None and self._closing_requested.is_set()
        ):
            return
        if self.state == EngineState.READY and self._last_completed_request == stop.request:
            self._complete_pause(stop)
            return
        if (self.state in (EngineState.SEARCHING, EngineState.STOPPING)
                and self._active_search is not None and self._active_search.request == stop.request
                and self._pause_stop is None):
            self._pause_stop = stop
            self.stop_search()

    def _complete_search(self, request: SearchRequest | AnalysisSearchRequest) -> None:
        self._last_completed_request = request
        self._active_search = None
        self._release_search_info()
        self._transition(EngineState.READY)

    def _complete_pause(self, stop: SearchStop) -> None:
        if (self._process is None or not self._process.is_running
                or (self._closing_requested is not None and self._closing_requested.is_set())):
            return
        self._last_completed_request = None
        self.pause_completed.emit(stop)

    @Slot()
    @Slot(object)
    def shutdown(self, gameover_result: str | None = None) -> None:
        if self._closing or self.state in (EngineState.QUITTING, EngineState.FINISHED):
            return
        if self.state in (EngineState.STOPPING, EngineState.AWAITING_SHUTDOWN):
            if self._deadline_ns is not None and monotonic_ns() >= self._deadline_ns:
                self._expire_recovery()
                return

        self._closing = True
        self._gameover_result = gameover_result
        if self.state == EngineState.SEARCHING:
            self.stop_search()
        elif self.state != EngineState.STOPPING:
            self._quit()

    def _transition(self, state: EngineState, timeout_ms: int | None = None) -> None:
        self.state = state
        self._deadline_ns = None
        if self._deadline is not None:
            self._deadline.stop()
            if timeout_ms is not None:
                self._deadline.start(timeout_ms)

    def _log(self, message: str) -> None:
        if self._legacy_debug:
            self.debug_log.emit(f"[{self.side}] {message}")
        if self._records_debug and (context := self._search_debug_context()) is not None:
            self._debug_inbox.post(LogKind.ENGINE, message, context)

    def _send(self, command: str, *, timeout_ms: int | None = None) -> bool:
        state = self.state
        if self._process is not None and self._process.send_line(command):
            if timeout_ms is not None and self.state == state:
                self._start_deadline(timeout_ms)
            if self._legacy_debug:
                self.debug_log.emit(f"[{self.side}] > {command}")
            if self._records_debug:
                kind = LogKind.ENGINE
                context = self._debug_context
                if command.startswith("position "):
                    kind, context = LogKind.POSITION, self._search_debug_context()
                elif command.startswith("go "):
                    kind, context = LogKind.GO, self._search_debug_context()
                elif command == "stop":
                    kind, context = LogKind.ENDED, self._search_debug_context()
                elif command in ("usi", "isready", "usinewgame", "quit") or command.startswith("gameover "):
                    kind = LogKind.PROTOCOL
                if context is not None:
                    self._debug_inbox.post(kind, command, context, LogDirection.SEND)
            return True
        self._fail(f"USI コマンドの送信に失敗しました: {command}")
        return False

    @Slot()
    def _on_started(self) -> None:
        if self.state == EngineState.QUITTING:
            # 起動中に終了を依頼された場合も、起動通知までイベントを処理する。
            if self._deadline_ns is not None:
                self._send_quit()
        elif self.state == EngineState.STARTING:
            self._transition(EngineState.WAIT_USI_OK, self.timeouts.initialization_ms)
            self._send("usi")

    @Slot(str)
    def _on_stdout(self, line: str) -> None:
        response = USIParser.parse(line)
        if line and self._legacy_debug:
            search = self._active_search
            live_info = (response.kind is ResponseKind.INFO and search is not None
                         and search.info_mailbox is not None)
            if not live_info or not self._legacy_info_sent:
                self.debug_log.emit(f"[{self.side}] < {line}")
            if live_info:
                self._legacy_info_sent = True
        capture = self._debug_inbox.capture_token if self._debug_inbox is not None else None
        context = self._search_debug_context() if capture and capture[0] and line else None
        if context is not None:
            observed, utc = perf_counter_ns(), time_ns()
        self._handle_response(response)
        # Deliver ready/bestmove/info to their own consumers before publishing diagnostic text.
        if context is not None:
            kind = _REPLY_LOG_KINDS.get(response.kind, LogKind.ENGINE)
            self._debug_inbox.post(kind, line, context, LogDirection.RECEIVE,
                                   observed_ns=observed, utc_ns=utc, capture=capture)

    def _handle_response(self, response: USIResponse) -> None:
        if (self.state == EngineState.SEARCHING and self._experimental_enabled
                and self._experimental_check.manifest.reference is not None
                and response.kind != ResponseKind.BEST_MOVE):
            self._last_reference_info = response.text if response.kind == ResponseKind.INFO else None
        if self.state == EngineState.WAIT_USI_OK and response.kind == ResponseKind.ID:
            entry = USIParser.parse_identity(response.text)
            if entry is not None:
                field, value = entry
                self._identity = replace(self._identity, **{field: value})
        elif self.state == EngineState.WAIT_USI_OK and response.kind == ResponseKind.OPTION:
            if self._declared_options is not None:
                if len(self._declared_options) >= 256 or len(response.text) > 4096:
                    self._declared_options = None
                else:
                    self._declared_options.append(response.text)
            name = response.text.casefold().split(maxsplit=2)[:2]
            if name == ["name", WDL_OPTION_NAME.casefold()]:
                self._wdl_option = not self._wdl_option_seen and USIParser.parse_wdl_option(response.text)
                self._wdl_option_seen = True
            elif name == ["name", EXPERIMENTAL_WDL_OPTION.casefold()]:
                self._experimental_option = (not self._experimental_seen
                                             and USIParser.parse_wdl_option(response.text, EXPERIMENTAL_WDL_OPTION))
                self._experimental_seen = True
            elif (self._analysis_multipv is not None or self._experimental_check is not None) and name == ["name", "multipv"]:
                self._multipv_option = None if self._multipv_seen else USIParser.parse_multipv_option(response.text)
                self._multipv_seen = True
        elif self.state == EngineState.WAIT_USI_OK and response.kind == ResponseKind.USI_OK:
            files = None
            if self._identify_files:
                options = tuple(self._declared_options) if self._declared_options is not None else None
                files = identify_analysis_files(Path(self.engine_path).absolute(), self._binary_hash, self.arguments,
                                                self._identity, options, self._closing_requested)
                if self._closing_requested is not None and self._closing_requested.is_set():
                    return
                if self._required_files is not None and files != self._required_files:
                    self._fail("評価ファイルまたはUSI設定を保存時と同一と確認できません。")
                    return
            self._verified_files = files
            if self._experimental_check is not None:
                self._transition(EngineState.WAIT_EXPERIMENTAL, self.timeouts.initialization_ms)
                self.experimental_checked.emit(self.side, self._experimental_problem(files))
            else:
                self._send_initial_options()
        elif self.state == EngineState.WAIT_READY_OK and response.kind == ResponseKind.READY_OK:
            if self._identify_files:
                engine = Path(self.engine_path).absolute()
                options = tuple(self._declared_options) if self._declared_options is not None else None
                files = identify_analysis_files(engine, file_sha256(engine, self._closing_requested), self.arguments,
                                                self._identity, options, self._closing_requested)
                if self._closing_requested is not None and self._closing_requested.is_set():
                    return
                if files != self._analysis_capabilities.files:
                    self._fail("初期化中にエンジン・評価ファイル・設定が変更されました。")
                    return
            if self._send("usinewgame"):
                self._transition(EngineState.READY)
                if self._analysis_multipv is not None:
                    self.analysis_ready.emit(self._process.process_id, self._identity, self._analysis_capabilities)
                else:
                    self.identity_ready.emit(self._identity)
                    self.ready.emit(self._process.process_id)
        elif response.kind == ResponseKind.BEST_MOVE and self.state in (
            EngineState.SEARCHING, EngineState.STOPPING,
        ):
            self._on_bestmove(response.text)
        elif response.kind == ResponseKind.INFO and self.state == EngineState.SEARCHING:
            if self._active_search.info_mailbox is None:
                self.info.emit(self._active_search.request, response.text)
            elif self._search_info is not None and not self._active_search.cancelled and not (
                self._closing_requested is not None and self._closing_requested.is_set()
            ):
                accepts_first_move = self._accept_analysis_first_move if self._analysis_moves is not None else None
                if self._info_buffer.offer(response.text, accepts_first_move=accepts_first_move):
                    if not self._info_timer.isActive():
                        self._info_timer.start()
                else:
                    self._flush_search_info(extra=response.text)

    def _experimental_problem(self, files: AnalysisFiles | None) -> str:
        if not self._wdl_option or not self._experimental_option:
            return "必要なWDLオプション2つを確認できません。"
        if self._multipv_option is None or self._multipv_option.select(1) != 1:
            return "MultiPV 1を設定できません。"
        placement_options = [" ".join(text.split()) for text in self._declared_options or ()
                             if text.casefold().split(maxsplit=2)[:2] == ["name", "placementmoveorder"]]
        if placement_options != ["name PlacementMoveOrder type check default true"]:
            return "PlacementMoveOrderが有効と確認できません。"
        assert self._experimental_check is not None
        manifest = self._experimental_check.manifest
        reason = manifest.engine_problem(self._identity, files)
        if reason or manifest.reference is None:
            return reason
        return manifest.reference.package_problem(Path(self.engine_path).absolute(),
                                                  tuple(self._declared_options or ()), self._closing_requested)

    @Slot(bool)
    def _experimental_resolved(self, approved: bool) -> None:
        if (self.state is EngineState.WAIT_EXPERIMENTAL
                and (self._closing_requested is None or not self._closing_requested.is_set())):
            self._experimental_enabled = approved and self._experimental_check.allow_output
            self._send_initial_options()

    def _send_initial_options(self) -> None:
        count = 1
        option = self._multipv_option
        self._transition(EngineState.WAIT_READY_OK, self.timeouts.initialization_ms)
        requested = 1 if self._experimental_enabled else self._analysis_multipv
        if requested is not None and option is not None:
            count = option.select(requested)
            if not self._send(f"setoption name {option.name} value {count}"):
                return
        wdl_enabled = self._enable_wdl and self._wdl_option
        if wdl_enabled and not self._send(f"setoption name {WDL_OPTION_NAME} value true"):
            return
        if self._experimental_enabled and not self._send(f"setoption name {EXPERIMENTAL_WDL_OPTION} value true"):
            return
        self._analysis_capabilities = AnalysisCapabilities(option, count, self._verified_files, wdl_enabled=wdl_enabled)
        self._send("isready")

    def _flush_search_info(self, *, extra: str | None = None, reply: BestMoveResponse | None = None) -> None:
        if self._info_timer is not None and self._info_timer.isActive():
            self._info_timer.stop()
        batch = self._info_buffer.take()
        search, accumulator = self._active_search, self._search_info
        if search is None or accumulator is None or search.cancelled:
            return
        if extra is not None:
            batch += (extra,)
        updated = False
        for text in batch:
            info = USIParser.parse_info(text)
            if info is not None and self._accept_analysis_info(info) and accumulator.update(info):
                updated = True
        if updated or reply is not None:
            search.info_mailbox.publish(SearchUpdate(accumulator.snapshot(reply, self._last_reference_info), reply))

    def _release_search_info(self) -> None:
        if self._info_timer is not None:
            self._info_timer.stop()
        self._info_buffer.take()
        self._search_info = None
        self._last_reference_info = None
        self._analysis_moves = None

    def _accept_analysis_info(self, info: USISearchInfo) -> bool:
        if self._analysis_moves is None:
            return True
        if info.rank > self._analysis_capabilities.candidate_count:
            return False
        return not info.pv or self._accept_analysis_first_move(info.pv[0])

    def _accept_analysis_first_move(self, token: str) -> bool:
        if token in ("resign", "win"):
            return True
        assert self._analysis_moves is not None
        try:
            return move_from_usi(token) in self._analysis_moves
        except ValueError:
            return False

    def _on_bestmove(self, text: str) -> None:
        search = self._active_search
        cancelling = self.state == EngineState.SEARCHING and search.cancelled
        if self._deadline_ns is not None and not cancelling:
            now_ns = monotonic_ns()
            if now_ns >= self._deadline_ns:
                if self.state == EngineState.STOPPING:
                    self._expire_recovery()
                else:
                    self._search_timed_out(bestmove_received_ns=now_ns if text else None)
                return

        parts = text.split()
        if not parts:
            self._fail("Invalid bestmove response.")
            return

        if self.state == EngineState.STOPPING:
            stop, self._pause_stop = self._pause_stop, None
            if self._reported_failure and not self._closing:
                # stop の絶対期限とタイマーを引き継いで GUI の裁定を待つ。
                self._active_search = None
                self._release_search_info()
                self.state = EngineState.AWAITING_SHUTDOWN
                return
            self._complete_search(search.request)
            if self._closing:
                self._quit()
            elif stop is not None:
                self._complete_pause(stop)
            else:
                self.search_stopped.emit(search.request)
            return

        if cancelling:
            # The reply arrived before the queued stop request. The request can now acknowledge READY.
            self._complete_search(search.request)
            return

        response = USIParser.parse_bestmove(text)
        if self._analysis_multipv is not None:
            if response.kind is BestMoveKind.INVALID:
                self._fail("不正なUSI応答: bestmove")
            elif response.kind is BestMoveKind.MOVE and response.move not in self._analysis_moves:
                self._fail("エンジンが検討局面の合法手を返しませんでした。")
            else:
                self._flush_search_info(reply=response)
                self._complete_search(search.request)
                self.analysis_finished.emit(search.request)
            return
        if response.kind == BestMoveKind.WIN:
            self._fail("未対応のUSI応答: bestmove win")
            return
        if response.kind == BestMoveKind.INVALID:
            self._fail(f"Invalid bestmove response: {text}")
            return

        self._flush_search_info(reply=response)
        self._complete_search(search.request)
        if response.kind == BestMoveKind.RESIGN:
            self._resignation_reported = True
            self.resigned.emit(search.request)
        else:
            self.move_ready.emit(search.request, response.move)

    @Slot(str)
    def _on_stderr(self, line: str) -> None:
        if self._legacy_debug:
            self.debug_log.emit(f"[{self.side}] ! {line}")
        if self._records_debug and self._debug_context is not None:
            self._debug_inbox.post(LogKind.ENGINE, line, self._debug_context, LogDirection.STDERR)

    @Slot(str, int)
    def _on_oversized_line(self, channel: str, limit: int) -> None:
        if channel == "stdout":
            self._last_reference_info = None
        if self._legacy_debug or self._records_debug:
            message = f"USI {channel}: 上限 {limit} バイトを超えた行を除外しました。"
            if self._legacy_debug:
                self.debug_log.emit(f"[{self.side}] {message}")
            if self._records_debug and self._debug_context is not None:
                self._debug_inbox.post(LogKind.OVERSIZED, message, self._debug_context)

    @Slot()
    def _on_timeout(self) -> None:
        if self._deadline_ns is not None:
            remaining_ns = self._deadline_ns - monotonic_ns()
            if remaining_ns > 0:
                self._arm_deadline(remaining_ns)
                return
            if self.state == EngineState.SEARCHING:
                if self._active_search.cancelled:
                    self.stop_search()
                else:
                    self._search_timed_out()
            elif self.state in (EngineState.STOPPING, EngineState.AWAITING_SHUTDOWN):
                self._expire_recovery()
            elif self.state == EngineState.QUITTING:
                self._log("quit timeout. kill process.")
                self._kill_process()
            return
        if self.state in (EngineState.STARTING, EngineState.WAIT_USI_OK, EngineState.WAIT_EXPERIMENTAL,
                          EngineState.WAIT_READY_OK):
            self._report_failure(f"USI 応答期限切れ: {self.state.name}")
            self._quit()

    def _expire_recovery(self) -> None:
        if self.state == EngineState.AWAITING_SHUTDOWN:
            self._log("gameover 未送信: 回収期限までに GUI の終了指示が届きませんでした。")
        else:
            self._report_failure(f"USI 応答期限切れ: {self.state.name}")
            self._log("gameover 未送信: stop の応答期限までに bestmove を回収できませんでした。")
        self._quit()

    def _search_timed_out(self, *, bestmove_received_ns: int | None = None) -> None:
        self._report_failure("USI 応答期限切れ: SEARCHING")
        if bestmove_received_ns is not None:
            self._active_search = None
            self._release_search_info()
            self._transition(EngineState.AWAITING_SHUTDOWN)
            self._start_deadline(self.timeouts.stop_ms, started_ns=bestmove_received_ns)
        else:
            self.stop_search()

    def _report_failure(self, message: str) -> None:
        if self._reported_failure:
            return
        self._reported_failure = True
        if self._resignation_reported and self._gameover_result is None:
            self._log(f"gameover 未送信: 投了応答後のエンジン異常: {message}")
        request = self._active_search.request if self._active_search is not None else None
        context = (self._search_debug_context() or self._debug_context) if self._records_debug else None
        if self._legacy_debug:
            identifiers = f" ({_request_identifiers(request)})" if request else ""
            self.debug_log.emit(f"[{self.side}] 通信エラー: {message}{identifiers}")
        self._flush_search_info()
        self.error.emit(request, message)
        if context is not None:
            self._debug_inbox.post(LogKind.ERROR, message, context)

    def _fail(self, message: str) -> None:
        if self.state in (EngineState.STOPPING, EngineState.AWAITING_SHUTDOWN):
            self._log(f"gameover 未送信: {message}")
        self._report_failure(message)
        self._quit()

    def _quit(self) -> None:
        if self.state in (EngineState.QUITTING, EngineState.FINISHED):
            return
        was_starting = self.state == EngineState.STARTING
        can_notify = self.state in (EngineState.READY, EngineState.AWAITING_SHUTDOWN)
        result = self._gameover_result
        self._transition(EngineState.QUITTING)
        if self._process is None or not self._process.is_running:
            if result is not None:
                self._log(f"gameover {result} 未送信: エンジンが終了しました。")
            self._finish()
        elif was_starting:
            # 起動通知が来ない場合にも終了期限で回収する。
            self._start_deadline(self.timeouts.quit_ms)
        else:
            if result is not None and can_notify and not self._send(f"gameover {result}"):
                self._log(f"gameover {result} 未送信: コマンドを書き込めませんでした。")
            self._send_quit()

    def _send_quit(self) -> None:
        if self.state != EngineState.QUITTING:
            return
        timeout_ms = self.timeouts.quit_ms if self._deadline_ns is None else None
        if not self._send("quit", timeout_ms=timeout_ms) and self.state == EngineState.QUITTING:
            self._kill_process()

    def _kill_process(self) -> None:
        self._transition(EngineState.QUITTING)
        if self._process.is_running:
            self._process.kill()
        else:
            self._finish()

    @Slot(str)
    def _on_process_error(self, message: str) -> None:
        if self.state == EngineState.FINISHED:
            return
        if self.state != EngineState.QUITTING:
            self._fail(message)
        elif not self._process.is_running:
            self._finish()

    @Slot(int, object)
    def _on_process_finished(self, code: int, status: object) -> None:
        if self.state == EngineState.QUITTING and self._resignation_reported and code != 0:
            self._log(f"投了後のエンジン回収: {status.name}, exit_code={code}")
        if self.state not in (EngineState.QUITTING, EngineState.FINISHED):
            message = f"エンジンが予期せず終了しました: {status.name}, exit_code={code}"
            if self.state in (EngineState.STOPPING, EngineState.AWAITING_SHUTDOWN):
                self._log(f"gameover 未送信: {message}")
            self._report_failure(message)
        self._finish()

    def _finish(self) -> None:
        if self.state == EngineState.FINISHED:
            return
        self._transition(EngineState.FINISHED)
        self._active_search = None
        self._release_search_info()
        self._pause_stop = None
        self.finished.emit()
        if self._records_debug and self._debug_context is not None:
            self._debug_inbox.post(LogKind.ENDED, "エンジン終了", self._debug_context)
