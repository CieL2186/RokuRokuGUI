"""One resident USI engine for interactive and single-position analysis."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from itertools import count
from pathlib import Path
from threading import Event
from uuid import uuid4

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

from source.engine.ai_worker import AIWorker, AnalysisCapabilities, EngineSearch, EngineTimeouts
from source.engine.analysis_files import AnalysisFiles
from source.engine.analysis_target import AnalysisTarget
from source.engine.search_info import SearchContext, SearchEngine, SearchMailbox, SearchUpdate
from source.engine.search_limits import AnalysisSearchSettings
from source.engine.search_request import AnalysisSearchRequest, SearchStop
from source.engine.usi_parser import USIIdentity


class AnalysisState(Enum):
    IDLE = auto()
    STARTING = auto()
    READY = auto()
    SEARCHING = auto()
    STOPPING = auto()
    STOPPED = auto()
    COMPLETE = auto()
    CLOSING = auto()
    FAILED = auto()


@dataclass(frozen=True, slots=True)
class AnalysisEngine:
    """An executable whose 66-shogi compatibility was checked by the caller."""

    path: str
    arguments: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    request: AnalysisSearchRequest
    update: SearchUpdate


@dataclass(frozen=True, slots=True)
class _ActiveSearch:
    request: AnalysisSearchRequest
    mailbox: SearchMailbox
    cancellation: Event


class AnalysisController(QObject):
    """GUI-thread owner of the worker, the latest target and the visible result."""

    state_changed = Signal(object)
    search_completed = Signal(object)
    engine_reaped = Signal()
    _search_requested = Signal(object)
    _stop_requested = Signal(object)
    _shutdown_requested = Signal()

    def __init__(
        self, parent: QObject | None = None, *, can_open: Callable[[], bool] | None = None,
        timeouts: EngineTimeouts = EngineTimeouts(), debounce_ms: int = 50, identify_files: bool = False,
    ) -> None:
        super().__init__(parent)
        self._can_open = can_open
        self._timeouts = timeouts
        self._identify_files = identify_files
        self._required_files: AnalysisFiles | None = None
        self._enable_wdl = True
        self._state = AnalysisState.IDLE
        self._sessions = count(1)
        self._searches = count(1)
        self._session_id: int | None = None
        self._engine_generation = 0
        self._engine_run_id: str | None = None
        self._position_revision = 0
        self._engine: AnalysisEngine | None = None
        self._settings = AnalysisSearchSettings()
        self._target: AnalysisTarget | None = None
        self._active: _ActiveSearch | None = None
        self._stop: SearchStop | None = None
        self._result: AnalysisResult | None = None
        self._automatic = False
        self._pending = False
        self._restart_after_reap = False
        self._error: str | None = None

        self._thread: QThread | None = None
        self._worker: AIWorker | None = None
        self._closing: Event | None = None
        self._pid: int | None = None
        self._identity: USIIdentity | None = None
        self._capabilities: AnalysisCapabilities | None = None
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(debounce_ms)
        self._debounce.timeout.connect(self._advance)
        self._reaper = QTimer(self)
        self._reaper.setSingleShot(True)
        self._reaper.setInterval(1)
        self._reaper.timeout.connect(self._reap_thread)

    @property
    def state(self) -> AnalysisState:
        return self._state

    @property
    def busy(self) -> bool:
        return self._thread is not None

    @property
    def is_open(self) -> bool:
        return self._session_id is not None

    @property
    def session_id(self) -> int | None:
        return self._session_id

    @property
    def pid(self) -> int | None:
        return self._pid

    @property
    def capabilities(self) -> AnalysisCapabilities | None:
        return self._capabilities

    @property
    def identity(self) -> USIIdentity | None:
        return self._identity

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def auto_search(self) -> bool:
        return self._automatic

    def result(self) -> AnalysisResult | None:
        if self._active is not None and self._stop is None and self._is_current(self._active.request):
            return AnalysisResult(self._active.request, self._active.mailbox.read())
        return self._result

    def open(
        self, engine: AnalysisEngine, target: AnalysisTarget | None = None, *,
        settings: AnalysisSearchSettings = AnalysisSearchSettings(), required_files: AnalysisFiles | None = None,
        enable_wdl: bool = True,
    ) -> bool:
        if self.is_open or self.busy or (self._can_open is not None and not self._can_open()):
            return False
        self._session_id = next(self._sessions)
        self._position_revision = 1
        self._engine = engine
        self._required_files = required_files
        self._enable_wdl = enable_wdl
        self._settings = settings
        self._target = target
        return self.start()

    def start(self) -> bool:
        if not self.is_open or (self.busy and self._error is not None):
            return False
        if self._active is not None and self._stop is None:
            return True
        self._automatic = True
        self._pending = self._target is not None
        self._result = None
        self._error = None
        if not self.busy:
            self._start_engine()
        else:
            self._advance()
        return True

    def set_target(self, target: AnalysisTarget | None) -> None:
        if not self.is_open or target == self._target:
            return
        self._target = target
        self._position_revision += 1
        self._result = None
        self._pending = self._automatic and target is not None
        if self._pending:
            self._debounce.start()
        else:
            self._debounce.stop()
        self._cancel_search()
        self._advance()

    def stop(self) -> None:
        if not self.is_open:
            return
        self._automatic = False
        self._pending = False
        self._debounce.stop()
        self._cancel_search(keep_result=True)
        self._advance()

    def configure(self, engine: AnalysisEngine, settings: AnalysisSearchSettings) -> None:
        if not self.is_open or (engine == self._engine and settings == self._settings):
            return
        restart = engine != self._engine or settings.multipv != self._settings.multipv
        self._engine, self._settings = engine, settings
        self._result = None
        self._pending = self._automatic and self._target is not None
        if restart and self.busy:
            self._restart_after_reap = True
            self._shutdown_engine()
        else:
            self._cancel_search()
            self._advance()

    def close(self) -> None:
        if not self.is_open:
            return
        self._session_id = None
        self._target = None
        self._automatic = self._pending = self._restart_after_reap = False
        self._debounce.stop()
        self._result = None
        self._error = None
        if self.busy:
            self._shutdown_engine()
        else:
            self._set_state(AnalysisState.IDLE)

    def _set_state(self, state: AnalysisState) -> None:
        if self._state is not state:
            self._state = state
            self.state_changed.emit(state)

    def _start_engine(self) -> None:
        assert self._engine is not None
        self._engine_generation += 1
        self._engine_run_id = uuid4().hex
        self._closing = Event()
        self._thread = QThread(self)
        self._worker = AIWorker(
            "analysis", self._engine.path, arguments=self._engine.arguments,
            timeouts=self._timeouts, closing_requested=self._closing, analysis_multipv=self._settings.multipv,
            identify_files=self._identify_files, required_files=self._required_files,
            enable_wdl=self._enable_wdl,
        )
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.start)
        self._search_requested.connect(self._worker.search)
        self._stop_requested.connect(self._worker.pause_search)
        self._shutdown_requested.connect(self._worker.shutdown)
        self._worker.analysis_ready.connect(self._on_ready)
        self._worker.analysis_finished.connect(self._on_completed)
        self._worker.pause_completed.connect(self._on_stopped)
        self._worker.search_rejected.connect(self._on_rejected)
        self._worker.error.connect(self._on_error)
        self._worker.finished.connect(self._thread.quit)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._reap_thread)
        self._thread.start()
        self._set_state(AnalysisState.STARTING)

    def _shutdown_engine(self, state: AnalysisState = AnalysisState.CLOSING) -> None:
        assert self._closing is not None
        if self._active is not None:
            self._active.cancellation.set()
            self._active.mailbox.close()
        if not self._closing.is_set():
            self._closing.set()
            self._shutdown_requested.emit()
        self._set_state(state)

    @Slot()
    def _advance(self) -> None:
        if self._closing is None or self._closing.is_set() or self._pid is None or self._error is not None:
            return
        if self._active is not None:
            return
        if not self._automatic:
            self._set_state(AnalysisState.STOPPED)
        elif self._pending and not self._debounce.isActive():
            self._dispatch()
        else:
            self._set_state(AnalysisState.COMPLETE if self._result is not None else AnalysisState.READY)

    def _dispatch(self) -> None:
        assert self._session_id is not None and self._target is not None
        assert self._engine is not None and self._identity is not None
        request = AnalysisSearchRequest(
            self._session_id, self._engine_generation, self._position_revision, next(self._searches),
        )
        engine = SearchEngine(request.engine_generation, self._identity, Path(self._engine.path).name, self._engine_run_id)
        context = SearchContext(request.search_id, engine, self._target.position, self._target.confirmed_plies,
                                phase_ply=self._target.phase_ply, analysis_position_id=self._target.position_id)
        self._active = _ActiveSearch(request, SearchMailbox(context), Event())
        self._pending = False
        self._result = None
        go, timeout = self._settings.limits()
        self._search_requested.emit(EngineSearch(
            request, self._target.position_command, go, timeout,
            cancellation=self._active.cancellation, info_mailbox=self._active.mailbox,
        ))
        self._set_state(AnalysisState.SEARCHING)

    def _cancel_search(self, *, keep_result: bool = False) -> None:
        if self._active is None or self._stop is not None or self._closing is None or self._closing.is_set():
            return
        self._active.cancellation.set()
        update = self._active.mailbox.close()
        if keep_result and self._is_current(self._active.request):
            self._result = AnalysisResult(self._active.request, SearchUpdate(update.snapshot))
        self._stop = SearchStop(self._active.request, self._active.request.search_id)
        self._stop_requested.emit(self._stop)
        self._set_state(AnalysisState.STOPPING)

    def _is_current(self, request: AnalysisSearchRequest) -> bool:
        return (request.session_id == self._session_id and request.engine_generation == self._engine_generation
                and request.position_revision == self._position_revision)

    def _accept_signal(self) -> bool:
        return self.sender() is self._worker and self._closing is not None and not self._closing.is_set()

    @Slot(int, object, object)
    def _on_ready(self, pid: int, identity: USIIdentity, capabilities: AnalysisCapabilities) -> None:
        if self._accept_signal():
            self._pid, self._identity, self._capabilities = pid, identity, capabilities
            self._advance()

    @Slot(object)
    def _on_completed(self, request: AnalysisSearchRequest) -> None:
        if (not self._accept_signal() or self._active is None or self._active.request != request
                or self._stop is not None or not self._is_current(request)):
            return
        result = AnalysisResult(request, self._active.mailbox.close())
        self._result = result
        self._active = None
        self._advance()
        self.search_completed.emit(result)

    @Slot(object)
    def _on_stopped(self, stop: SearchStop) -> None:
        if self._accept_signal() and self._stop is not None and stop == self._stop:
            self._active = self._stop = None
            self._advance()

    @Slot(object, str)
    def _on_rejected(self, request: AnalysisSearchRequest, message: str) -> None:
        if self._accept_signal() and self._active is not None and self._active.request == request:
            self._fail(message if self._is_current(request) else "検討エンジンが次の探索を開始できませんでした。")

    @Slot(object, str)
    def _on_error(self, request: AnalysisSearchRequest | None, message: str) -> None:
        if self._accept_signal():
            if request is not None and (not self._is_current(request) or self._active is None
                                        or self._active.request != request):
                message = "旧探索の回収に失敗したため、検討エンジンを終了します。"
            self._fail(message)

    def _fail(self, message: str) -> None:
        self._error = message
        self._automatic = self._pending = False
        self._debounce.stop()
        self._shutdown_engine(AnalysisState.FAILED)

    @Slot()
    def _reap_thread(self) -> None:
        if self._thread is None:
            return
        if not self._thread.wait(0):
            self._reaper.start()
            return
        self._thread.deleteLater()
        self._thread = self._worker = self._closing = None
        self._pid = self._identity = self._capabilities = None
        self._active = self._stop = None
        if self._restart_after_reap:
            self._restart_after_reap = False
            self._error = None
            self._start_engine()
            return
        elif not self.is_open:
            self._set_state(AnalysisState.IDLE)
        else:
            if self._error is None:
                self._error = "検討エンジンが終了しました。"
            self._set_state(AnalysisState.FAILED)
        self.engine_reaped.emit()
