from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
from threading import Event

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from source.debug_log import DebugLogInbox, LogContext, LogKind
from source.engine.analysis_files import AnalysisFiles
from source.engine.experimental_wdl import ExperimentalWDLCheck
from source.engine.search_info import SearchMailbox
from source.engine.search_limits import FALLBACK_GO_COMMAND, MIN_SEARCH_RESPONSE_TIMEOUT_MS
from source.engine.search_request import AnalysisSearchRequest, SearchRequest, SearchStop
from source.engine.usi_parser import (
    BestMoveKind, MultiPVOption, USIIdentity, EXPERIMENTAL_NODES, EXPERIMENTAL_WDL_OPTION,
)
from source.engine.engine_transport import AnalysisTransport, EngineTransport
from source.engine.match_transport import MatchTransport
from source.engine.usi_transport import Kind, SearchKey, State, Timeouts


class EngineState(Enum):
    CREATED = auto()
    STARTING = auto()
    WAIT_EXPERIMENTAL = auto()
    WAIT_READY_OK = auto()
    READY = auto()
    SEARCHING = auto()
    STOPPING = auto()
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
        self._resignation_reported = False
        self._closing = False
        self._gameover_result: str | None = None
        self._reported_failure = False
        self._transport: EngineTransport | None = None
        self._transport_finished = False
        self.result_clock_ns: int | None = None
        self.result_monotonic_ns: int | None = None
        self._analysis_multipv = analysis_multipv
        self._enable_wdl = enable_wdl
        self._experimental_check = experimental_check
        self._experimental_enabled = False
        if experimental_check is not None:
            self.experimental_checked.connect(experimental_check.report)
            experimental_check.resolved.connect(self._experimental_resolved)
        self._analysis_capabilities = AnalysisCapabilities(None, 1)
        self._identify_files = identify_files or experimental_check is not None
        self._required_files = required_files
        self._debug_inbox: DebugLogInbox | None = None
        self._debug_context: LogContext | None = None
        self._legacy_debug = analysis_multipv is None

    def set_debug_log(self, inbox: DebugLogInbox, context: LogContext, *, legacy: bool) -> None:
        """Set the debug context before starting the transport."""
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

    def start_match(self, generation: int) -> None:
        if self._analysis_multipv is not None:
            raise ValueError("Expected a match engine")
        self._start(generation)

    def start_analysis(self, generation: int) -> None:
        if self._analysis_multipv is None:
            raise ValueError("Expected an analysis engine")
        self._start(generation)

    def _start(self, generation: int) -> None:
        if self.state is not EngineState.CREATED:
            return
        options = dict(generation=generation, side=self.side, cancelled=self._closing_requested or Event(),
                       timeouts=Timeouts(self.timeouts.startup_ms, self.timeouts.initialization_ms,
                                         self.timeouts.stop_ms, self.timeouts.quit_ms))
        if self._analysis_multipv is not None:
            self._transport = AnalysisTransport(
                self.engine_path, self.arguments, **options, identify_files=self._identify_files,
                required_files=self._required_files, multipv=True)
        else:
            check = self._experimental_check
            self._transport = MatchTransport(
                self.engine_path, self.arguments, **options,
                manifest=check.manifest if check is not None else None, inbox=self._debug_inbox,
                context=self._debug_context, legacy=self._legacy_debug)
        self._poll_timer = QTimer(self)
        self._poll_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._poll_timer.timeout.connect(self._poll_transport)
        self._poll_timer.start(3)
        self.state = EngineState.STARTING
        self._transport.start()

    def _initialize(self):
        transport = self._transport
        if transport.state is not State.CONFIGURING or self._closing:
            return
        requested = 1 if self._experimental_enabled else self._analysis_multipv
        options, count = transport.handshake.commands(requested, self._enable_wdl, self._experimental_enabled)
        transport.candidate_count = count
        self._analysis_capabilities = AnalysisCapabilities(
            transport.handshake.multipv, count, transport.files, wdl_enabled=self._enable_wdl and transport.handshake.wdl)
        transport.initialize(options)
        self.state = EngineState.WAIT_READY_OK

    def _key(self, request: SearchRequest | AnalysisSearchRequest) -> SearchKey:
        session = request.session_id if isinstance(request, AnalysisSearchRequest) else request.match_id
        return SearchKey(self._transport.generation, session, request.search_id)

    @Slot(object)
    def search(self, search: EngineSearch):
        request = search.request
        if isinstance(request, AnalysisSearchRequest):
            accepted = (self._analysis_multipv is not None and self._transport is not None
                        and request.engine_generation == self._transport.generation)
        else:
            accepted = self._analysis_multipv is None and request.side == self.side
        if self.state is not EngineState.READY or self._closing or not accepted or search.info_mailbox is None:
            self.search_rejected.emit(request, f"探索を受け付けられません: {self.state.name}")
            return
        if search.cancelled:
            self._last_completed_request = request
            return
        context = search.info_mailbox.context
        check = self._experimental_check
        options = ()
        if (self._experimental_enabled and check.manifest.reference is not None
                and (check.revoked.is_set() or context.undo_generation != check.undo_generation)):
            self._experimental_enabled = False
            options = (f"setoption name {EXPERIMENTAL_WDL_OPTION} value false",)
        trial = (check.manifest.source if self._experimental_enabled
                 and search.go_command == f"go nodes {EXPERIMENTAL_NODES}"
                 and context.undo_generation == check.undo_generation else None)
        transport = self._transport
        timeout = search.response_timeout_ms
        if self._analysis_multipv is None:
            if timeout is None:
                timeout = self.timeouts.search_ms
            transport.search_context = search.debug_context
            transport.response_timeout_ms = timeout
        self.result_monotonic_ns = self.result_clock_ns = None
        self._active_search = search
        self.state = EngineState.SEARCHING
        self._poll_timer.setInterval(3)
        if self._records_debug and search.debug_context is not None:
            self._debug_inbox.post(LogKind.SEARCH, "探索開始", search.debug_context)
        try:
            transport.search(self._key(request),
                             context, search.position_command, search.go_command, timeout_ms=timeout,
                             options=options, cancellation=search.cancellation,
                             wdl_enabled=self._enable_wdl and transport.handshake.wdl,
                             experimental=trial, strict_reference=trial is not None and check.manifest.reference is not None)
        except (RuntimeError, ValueError) as exc:
            self._report_failure(str(exc))

    @Slot()
    def _poll_transport(self):
        transport = self._transport
        for message in transport.take_messages():
            self._log(message)
        for event in transport.poll(8):
            if event.generation != transport.generation:
                continue
            if event.kind is Kind.FINISHED:
                self._transport_finished = True
                break
            if event.kind is Kind.ERROR:
                if event.text.startswith("USI timeout: "):
                    message = event.text.replace("USI timeout: ", "USI 応答期限切れ: ")
                else:
                    message = event.text
                if message.startswith("Engine exited:"):
                    message = f"エンジンが予期せず終了しました。{message}"
                if not self._closing or event.key is not None or event.text.startswith("USI I/O:"):
                    self._report_failure(message)
                continue
            if self._closing:
                continue
            if event.kind is Kind.USI_OK:
                if self._experimental_check is not None:
                    self.state = EngineState.WAIT_EXPERIMENTAL
                    self.experimental_checked.emit(self.side, transport.problem)
                else:
                    self._initialize()
            elif event.kind is Kind.READY:
                self.state = EngineState.READY
                self._poll_timer.setInterval(15)
                if self._analysis_multipv is not None:
                    self.analysis_ready.emit(event.pid, transport.handshake.identity, self._analysis_capabilities)
                else:
                    self.identity_ready.emit(transport.handshake.identity)
                    self.ready.emit(event.pid)
            elif event.key is not None:
                self._deliver_result(event)

        if self._transport_finished and transport.reaped:
            remaining = transport.take_messages()
            for message in remaining:
                self._log(message)
            if remaining:
                return
            self._poll_timer.stop()
            self._finish()

    def _deliver_result(self, event):
        search = self._active_search
        if search is None:
            return
        request = search.request
        if event.key != self._key(request):
            return
        if event.kind is Kind.INFO:
            if not search.cancelled:
                search.info_mailbox.publish(event.update)
            return
        if event.kind not in (Kind.BESTMOVE, Kind.STOPPED):
            return
        stop, self._pause_stop = self._pause_stop, None
        self._active_search = None
        self._last_completed_request = request
        self.state = EngineState.READY
        self._poll_timer.setInterval(15)
        if stop is not None:
            self._last_completed_request = None
            self.pause_completed.emit(stop)
        elif event.kind is Kind.STOPPED:
            self.search_stopped.emit(request)
        elif not search.cancelled:
            search.info_mailbox.publish(event.update)
            if isinstance(request, AnalysisSearchRequest):
                self.analysis_finished.emit(request)
                return
            reply = event.update.reply
            self.result_clock_ns = event.clock_ns
            self.result_monotonic_ns = event.at_ns
            if reply.kind is BestMoveKind.RESIGN:
                self._resignation_reported = True
                self.resigned.emit(request)
            elif reply.kind is BestMoveKind.WIN:
                self._report_failure("未対応のUSI応答: bestmove win")
            else:
                self.move_ready.emit(request, reply.move)


    @Slot(object)
    def pause_search(self, stop: SearchStop) -> None:
        if self._closing or self._reported_failure:
            return
        if self._active_search is not None and self._active_search.request == stop.request:
            self._pause_stop = stop
            self.stop_search()
        elif self._last_completed_request == stop.request:
            self._last_completed_request = None
            self.pause_completed.emit(stop)

    @Slot()
    def stop_search(self) -> None:
        if self._active_search is not None and not self._closing:
            self.state = EngineState.STOPPING
            self._transport.stop(self._key(self._active_search.request))

    @Slot()
    @Slot(object)
    def shutdown(self, gameover_result: str | None = None) -> None:
        if self._closing:
            return
        self._closing = True
        self._gameover_result = gameover_result
        self._poll_timer.setInterval(3)
        if gameover_result and self._transport.state is State.FINISHED:
            self._log("gameover 未送信: エンジンが終了しました。")
        self._transport.close(gameover_result)

    def _log(self, message: str) -> None:
        if self._legacy_debug:
            self.debug_log.emit(f"[{self.side}] {message}")
        if self._records_debug and (context := self._search_debug_context()) is not None:
            self._debug_inbox.post(LogKind.ENGINE, message, context)

    def _experimental_resolved(self, approved: bool) -> None:
        if (self.state is EngineState.WAIT_EXPERIMENTAL
                and (self._closing_requested is None or not self._closing_requested.is_set())):
            self._experimental_enabled = approved and self._experimental_check.allow_output
            self._initialize()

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
        self.error.emit(request, message)
        if not self._closing and self._transport.state not in (State.STOPPING, State.AWAITING_SHUTDOWN):
            self.shutdown()
        if context is not None:
            self._debug_inbox.post(LogKind.ERROR, message, context)

    def _finish(self) -> None:
        if self.state == EngineState.FINISHED:
            return
        self.state = EngineState.FINISHED
        self._active_search = None
        self._pause_stop = None
        self.finished.emit()
        if self._records_debug and self._debug_context is not None:
            self._debug_inbox.post(LogKind.ENDED, "エンジン終了", self._debug_context)
