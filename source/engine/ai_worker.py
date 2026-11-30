from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
from threading import Event

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from source.controller.match_controller import SearchRequest
from source.engine.usi_parser import ResponseKind, USIParser, move_from_usi
from source.engine.usi_process import USIProcess


class EngineState(Enum):
    CREATED = auto()
    STARTING = auto()
    WAIT_USI_OK = auto()
    WAIT_READY_OK = auto()
    READY = auto()
    SEARCHING = auto()
    STOPPING = auto()
    QUITTING = auto()
    FINISHED = auto()


@dataclass(frozen=True)
class EngineTimeouts:
    startup_ms: int = 10_000
    initialization_ms: int = 60_000
    search_ms: int | None = 30_000
    stop_ms: int = 1_000
    quit_ms: int = 1_000


@dataclass(frozen=True)
class EngineSearch:
    request: SearchRequest
    position_command: str
    go_command: str = "go depth 1"


class AIWorker(QObject):
    ready = Signal(int)
    move_ready = Signal(object, object)
    search_stopped = Signal(object)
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
    ) -> None:
        super().__init__()
        self.side = side
        self.engine_path = engine_path
        self.arguments = arguments
        self.timeouts = timeouts
        self.state = EngineState.CREATED
        self._closing_requested = closing_requested
        self._active_search: EngineSearch | None = None
        self._closing = False
        self._gameover_result: str | None = None
        self._reported_failure = False
        self._process: USIProcess | None = None
        self._deadline: QTimer | None = None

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

        self._process.started.connect(self._on_started)
        self._process.stdout_line.connect(self._on_stdout)
        self._process.stderr_line.connect(self._on_stderr)
        self._process.error.connect(self._on_process_error)
        self._process.finished.connect(self._on_process_finished)

        self._transition(EngineState.STARTING, self.timeouts.startup_ms)
        self._log(f"start: {self.engine_path}")
        try:
            self._process.start(self.engine_path, self.arguments)
        except (OSError, ValueError) as exc:
            self._fail(str(exc))

    @Slot(object)
    def search(self, search: EngineSearch) -> None:
        if self._closing_requested is not None and self._closing_requested.is_set():
            return
        if self.state != EngineState.READY or search.request.side != self.side:
            self.search_rejected.emit(search.request, f"探索を受け付けられません: {self.state.name}")
            return

        self._active_search = search
        self._transition(EngineState.SEARCHING, self.timeouts.search_ms)
        if self._send(search.position_command):
            self._send(search.go_command)

    @Slot()
    def stop_search(self) -> None:
        if self.state != EngineState.SEARCHING:
            return
        self._transition(EngineState.STOPPING, self.timeouts.stop_ms)
        self._send("stop")

    @Slot()
    @Slot(object)
    def shutdown(self, gameover_result: str | None = None) -> None:
        if self._closing or self.state in (EngineState.QUITTING, EngineState.FINISHED):
            return
        self._closing = True
        self._gameover_result = gameover_result
        if self.state == EngineState.SEARCHING:
            self.stop_search()
        elif self.state != EngineState.STOPPING:
            self._quit()

    def _transition(self, state: EngineState, timeout_ms: int | None = None) -> None:
        self.state = state
        if self._deadline is not None:
            self._deadline.stop()
            if timeout_ms is not None:
                self._deadline.start(timeout_ms)

    def _log(self, message: str) -> None:
        self.debug_log.emit(f"[{self.side}] {message}")

    def _send(self, command: str) -> bool:
        self._log(f"> {command}")
        if self._process is not None and self._process.send_line(command):
            return True
        self._fail(f"USI コマンドの送信に失敗しました: {command}")
        return False

    @Slot()
    def _on_started(self) -> None:
        if self.state == EngineState.QUITTING:
            # 起動中に終了を依頼された場合も、起動通知までイベントを処理する。
            self._send("quit")
        elif self.state == EngineState.STARTING:
            self._transition(EngineState.WAIT_USI_OK, self.timeouts.initialization_ms)
            self._send("usi")

    @Slot(str)
    def _on_stdout(self, line: str) -> None:
        if line:
            self._log(f"< {line}")
        response = USIParser.parse(line)
        if self.state == EngineState.WAIT_USI_OK and response.kind == ResponseKind.USI_OK:
            self._transition(EngineState.WAIT_READY_OK, self.timeouts.initialization_ms)
            self._send("isready")
        elif self.state == EngineState.WAIT_READY_OK and response.kind == ResponseKind.READY_OK:
            if self._send("usinewgame"):
                self._transition(EngineState.READY)
                self.ready.emit(self._process.process_id)
        elif response.kind == ResponseKind.BEST_MOVE and self.state in (
            EngineState.SEARCHING, EngineState.STOPPING,
        ):
            self._on_bestmove(response.text)
        elif response.kind == ResponseKind.INFO and self.state == EngineState.SEARCHING:
            self.info.emit(self._active_search.request, response.text)

    def _on_bestmove(self, text: str) -> None:
        search = self._active_search
        parts = text.split()
        if not parts:
            self._fail("Invalid bestmove response.")
            return

        if self.state == EngineState.STOPPING:
            self._active_search = None
            self._transition(EngineState.READY)
            if self._closing:
                self._quit()
            else:
                self.search_stopped.emit(search.request)
            return

        try:
            move = move_from_usi(parts[0])
        except ValueError as exc:
            self._fail(str(exc))
            return

        self._active_search = None
        self._transition(EngineState.READY)
        self.move_ready.emit(search.request, move)

    @Slot(str)
    def _on_stderr(self, line: str) -> None:
        self._log(f"! {line}")

    @Slot()
    def _on_timeout(self) -> None:
        if self.state == EngineState.QUITTING:
            self._log("quit timeout. kill process.")
            self._process.kill()
            return

        self._report_failure(f"USI 応答期限切れ: {self.state.name}")
        if self.state == EngineState.SEARCHING:
            self.shutdown()
        else:
            self._quit()

    def _report_failure(self, message: str) -> None:
        if self._reported_failure:
            return
        self._reported_failure = True
        request = self._active_search.request if self._active_search is not None else None
        self.error.emit(request, message)

    def _fail(self, message: str) -> None:
        self._report_failure(message)
        self._quit()

    def _quit(self) -> None:
        if self.state in (EngineState.QUITTING, EngineState.FINISHED):
            return
        was_starting = self.state == EngineState.STARTING
        result = self._gameover_result if self.state == EngineState.READY else None
        self._transition(EngineState.QUITTING, self.timeouts.quit_ms)
        if self._process is None or not self._process.is_running:
            self._finish()
        elif not was_starting:
            if result is not None:
                self._send(f"gameover {result}")
            if not self._send("quit"):
                self._process.kill()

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
        if self.state not in (EngineState.QUITTING, EngineState.FINISHED):
            self._report_failure(f"エンジンが予期せず終了しました: {status.name}, exit_code={code}")
        self._finish()

    def _finish(self) -> None:
        if self.state == EngineState.FINISHED:
            return
        self._transition(EngineState.FINISHED)
        self._active_search = None
        self.finished.emit()
