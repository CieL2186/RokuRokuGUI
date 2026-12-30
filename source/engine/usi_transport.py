"""Resident USI subprocess transport. No Qt objects or callbacks cross the boundary."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum, auto
from itertools import count
import locale
from pathlib import Path
from queue import Queue
import subprocess
from threading import Condition, Event as Cancellation, Lock, Thread
from time import perf_counter_ns
from typing import BinaryIO

from source.engine.pipe_thread import PipeThread
from source.engine.search_info import CompleteInfoBuffer, SearchContext, SearchInfoAccumulator, SearchUpdate
from source.engine.usi_parser import BestMoveKind, ExperimentalWDLSource, MAX_SEARCH_INFO_BYTES, ResponseKind, USIParser


class State(Enum):
    CREATED = auto()
    STARTING = auto()
    WAIT_USI_OK = auto()
    CONFIGURING = auto()
    WAIT_READY_OK = auto()
    PREPARING = auto()
    READY = auto()
    SEARCHING = auto()
    STOPPING = auto()
    AWAITING_SHUTDOWN = auto()
    QUITTING = auto()
    REAPING = auto()
    FINISHED = auto()


class Kind(Enum):
    STARTED = auto()
    USI_OK = auto()
    READY = auto()
    GO = auto()
    INFO = auto()
    BESTMOVE = auto()
    STOPPED = auto()
    ERROR = auto()
    FINISHED = auto()


@dataclass(frozen=True, slots=True)
class SearchKey:
    generation: int
    request_id: int
    search_id: int


@dataclass(frozen=True, slots=True)
class Event:
    kind: Kind
    generation: int
    at_ns: int
    key: SearchKey | None = None
    text: str = ""
    declarations: tuple[str, ...] = ()
    update: SearchUpdate | None = None
    pid: int | None = None
    exit_code: int | None = None


@dataclass(frozen=True, slots=True)
class Timeouts:
    startup_ms: int = 10_000
    initialization_ms: int = 60_000
    stop_ms: int = 1_000
    quit_ms: int = 1_000

    def __post_init__(self) -> None:
        if any(type(n) is not int or n <= 0 for n in (
                self.startup_ms, self.initialization_ms, self.stop_ms, self.quit_ms)):
            raise ValueError("Timeouts must be positive milliseconds")


@dataclass(slots=True)
class _Search:
    key: SearchKey
    accumulator: SearchInfoAccumulator
    buffer: CompleteInfoBuffer
    timeout_ms: int | None
    context: SearchContext
    cancellation: Cancellation | None = None
    legal_moves: frozenset | None = None
    info_lock: Lock = field(default_factory=Lock)
    dirty: bool = False
    stop_in_flight: bool = False
    last_info: str | None = None
    next_publish_ns: int = 0
    sending: bool = False
    sent: bool = False


_GENERATIONS = count(1)


def new_generation() -> int:
    return next(_GENERATIONS)


_MAX_LINE = 256 * 1024
_MAX_STDERR = 64 * 1024
_MAX_PENDING = 32
_PUBLISH_NS = 25_000_000
_PIPE_DRAIN_MS = 100


def _lines(stream: BinaryIO, limit: int, abort: Cancellation | None = None):
    """Frame split CRLF and LF records without buffering a whole pipe."""
    pending = bytearray()
    oversized = False
    while not (abort and abort.is_set()) and (chunk := stream.read(16 * 1024)):
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if not oversized:
                if len(pending) + len(part) > limit:
                    pending.clear()
                    oversized = True
                else:
                    pending.extend(part)
            if index < len(parts) - 1:
                yield None if oversized else bytes(pending).rstrip(b"\r")
                pending.clear()
                oversized = False
    if (pending or oversized) and not (abort and abort.is_set()):
        yield None if oversized else bytes(pending)


class UsiTransport:
    """One generation per process. Callers submit commands and drain events without waiting."""

    def __init__(self, executable: str, arguments: tuple[str, ...] = (), *,
                 timeouts: Timeouts = Timeouts(), encoding: str | None = None, generation: int | None = None):
        self.generation = new_generation() if generation is None else generation
        self._path = Path(executable).absolute()
        self._arguments = arguments
        self._timeouts = timeouts
        self._encoding = encoding or locale.getpreferredencoding(False)
        self._changed = Condition()
        self._state = State.CREATED
        self._deadline: int | None = None
        self._events: deque[Event] = deque()
        self._writes: Queue[tuple[str, ...] | None] = Queue(maxsize=8)
        self._stderr: deque[str] = deque(maxlen=16)
        self._declarations: list[str] = []
        self._active: _Search | None = None
        self._last_search = 0
        self._closing = False
        self._gameover: str | None = None
        self._failed = False
        self._kill = False
        self._abort_io = Cancellation()
        self._pid: int | None = None
        self._owner: Thread | None = None
        self._info_count = 0
        self._oversized_stdout = 0

    @property
    def state(self) -> State:
        with self._changed:
            return self._state

    @property
    def info_count(self) -> int:
        with self._changed:
            return self._info_count

    def pending_result(self, key: SearchKey) -> Event | None:
        with self._changed:
            return next((event for event in self._events
                         if event.kind is Kind.BESTMOVE and event.key == key), None)

    def poll(self, limit: int = _MAX_PENDING) -> tuple[Event, ...]:
        with self._changed:
            return tuple(self._events.popleft() for _ in range(min(limit, len(self._events))))

    @property
    def process_id(self) -> int | None:
        return self._pid

    @property
    def oversized_stdout(self) -> int:
        with self._changed:
            return self._oversized_stdout

    def stderr_tail(self) -> tuple[str, ...]:
        with self._changed:
            return tuple(self._stderr)

    def start(self) -> None:
        with self._changed:
            if self._state is not State.CREATED:
                raise RuntimeError("A transport owns only one process generation")
            self._transition(State.STARTING, self._timeouts.startup_ms)
            self._owner = Thread(target=self._run, name=f"usi-{self.generation}-owner")
            self._owner.start()

    def initialize(self, options: tuple[str, ...] = ()) -> None:
        self._validate_options(options)
        with self._changed:
            if self._state is not State.CONFIGURING:
                raise RuntimeError("Expected usiok before initialization")
            self._transition(State.WAIT_READY_OK, self._timeouts.initialization_ms)
            self._writes.put_nowait((*options, "isready"))

    def search(self, key: SearchKey, context: SearchContext, position: str, go: str, *,
               timeout_ms: int | None = None, options: tuple[str, ...] = (),
               wdl_enabled: bool = False, experimental: ExperimentalWDLSource | None = None,
               strict_reference: bool = False, cancellation: Cancellation | None = None) -> None:
        self._validate_options(options)
        if not position.startswith("position ") or not go.startswith("go "):
            raise ValueError("Expected position and go commands")
        if any(len(line) > _MAX_LINE or any(c in line for c in "\r\n\0") for line in (position, go)):
            raise ValueError("Commands must be single lines")
        if timeout_ms is not None and (type(timeout_ms) is not int or timeout_ms <= 0):
            raise ValueError("Invalid search timeout")
        if (key.generation != self.generation or key.search_id != context.search_id
                or context.engine.generation != key.generation):
            raise ValueError("Mismatched engine generation or search ID")
        with self._changed:
            if self._state is not State.READY or self._closing or self._failed:
                raise RuntimeError("Engine is not ready")
            if key.search_id <= self._last_search:
                raise ValueError("Search IDs must increase within a generation")
            # Leave room for go, the final snapshot, result, error and termination.
            if len(self._events) > _MAX_PENDING - 5:
                raise RuntimeError("Drain pending events before submitting another search")
            self._last_search = key.search_id
            self._active = _Search(key, SearchInfoAccumulator(
                context, wdl_enabled=wdl_enabled, experimental=experimental,
                strict_reference=strict_reference), CompleteInfoBuffer(), timeout_ms, context, cancellation)
            self._transition(State.SEARCHING, self._timeouts.initialization_ms)
            self._writes.put_nowait((*options, position, go))

    def stop(self, key: SearchKey) -> bool:
        with self._changed:
            if self._state is not State.SEARCHING or self._active.key != key:
                return False
            self._stop()
            return True

    def close(self, gameover: str | None = None) -> None:
        if gameover not in (None, "win", "lose", "draw"):
            raise ValueError("Invalid gameover result")
        with self._changed:
            if self._closing or self._state in (State.REAPING, State.FINISHED):
                return
            if self._state in (State.STOPPING, State.AWAITING_SHUTDOWN):
                self._check_deadline()
            self._closing = True
            # A queued result is no longer eligible for delivery after cancellation.
            self._events = deque(event for event in self._events
                                 if event.kind not in (Kind.GO, Kind.INFO, Kind.BESTMOVE))
            self._gameover = gameover
            if self._state is State.CREATED:
                self._finish(None)
            elif self._state is State.SEARCHING:
                self._stop()
            elif self._state not in (State.STARTING, State.STOPPING, State.QUITTING):
                self._quit()

    @property
    def reaped(self) -> bool:
        return self.state is State.FINISHED and (self._owner is None or not self._owner.is_alive())

    def join(self, timeout: float) -> bool:
        """For a test runner or shutdown coordinator only. GUI callers use poll()."""
        if self._owner is not None:
            self._owner.join(timeout)
        return self.reaped

    @staticmethod
    def _validate_options(options: tuple[str, ...]) -> None:
        if len(options) > 256 or any(not line.startswith("setoption name ") or len(line) > 4096
                                     or any(c in line for c in "\r\n\0") for line in options):
            raise ValueError("Invalid USI options")

    def _transition(self, state: State, timeout_ms: int | None = None, *, at_ns: int | None = None):
        self._state = state
        start = perf_counter_ns() if at_ns is None else at_ns
        self._deadline = None if timeout_ms is None else start + timeout_ms * 1_000_000
        self._changed.notify_all()

    def _emit(self, kind: Kind, at_ns: int | None = None, **fields):
        key = self._active.key if self._active else None
        event = Event(kind, self.generation, perf_counter_ns() if at_ns is None else at_ns,
                      key, pid=self._pid, **fields)
        if kind is Kind.INFO and self._events and self._events[-1].kind is Kind.INFO:
            self._events[-1] = event
        else:
            self._events.append(event)
        self._changed.notify_all()

    def _stop(self):
        self._transition(State.STOPPING, self._timeouts.stop_ms)
        if self._active.sending:
            self._writes.put_nowait(("stop",))

    def _quit(self):
        if self._state is State.QUITTING:
            return
        notify = self._gameover and self._state in (State.READY, State.AWAITING_SHUTDOWN)
        self._transition(State.QUITTING, self._timeouts.quit_ms)
        self._writes.put_nowait((f"gameover {self._gameover}", "quit") if notify else ("quit",))

    def _error(self, message: str):
        if not self._failed:
            self._failed = True
            self._emit(Kind.ERROR, text=message)

    def _finish(self, code: int | None):
        self._transition(State.FINISHED)
        self._emit(Kind.FINISHED, exit_code=code)
        self._active = None

    def _run(self):
        try:
            self._prepare()
            with self._changed:
                if self._closing:
                    self._finish(None)
                    return
            process = subprocess.Popen(
                [str(self._path), *self._arguments], cwd=self._path.parent,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, ValueError) as exc:
            with self._changed:
                self._error(f"FailedToStart: {exc}")
                self._finish(None)
            return

        workers = [
            PipeThread(target=self._write, args=(process.stdin,), name=f"usi-{self.generation}-stdin"),
            PipeThread(target=self._read, args=(process.stdout, False), name=f"usi-{self.generation}-stdout"),
            PipeThread(target=self._read, args=(process.stderr, True), name=f"usi-{self.generation}-stderr"),
        ]
        started = []
        try:
            with self._changed:
                self._pid = process.pid
                self._emit(Kind.STARTED)
                if self._closing or perf_counter_ns() >= self._deadline:
                    if not self._closing:
                        self._error("USI timeout: STARTING")
                    self._quit()
                else:
                    self._transition(State.WAIT_USI_OK, self._timeouts.initialization_ms)
                    self._writes.put_nowait(("usi",))
            for thread in workers:
                thread.start()
                started.append(thread)
            self._monitor(process)
        except (OSError, RuntimeError) as exc:
            with self._changed:
                self._error(str(exc))
        finally:
            with self._changed:
                self._kill = True
                self._changed.notify_all()
            code = self._reap_process(process)
            self._reap_pipes(started)
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
            with self._changed:
                if self._state not in (State.QUITTING, State.REAPING) or code != 0:
                    self._error(f"Engine exited: {code}")
                self._finish(code)

    def _reap_process(self, process: subprocess.Popen) -> int:
        # Only the owner uses this Popen handle. A timeout cannot certify exit.
        if process.poll() is None:
            try:
                process.kill()
            except OSError as exc:
                with self._changed:
                    self._error(f"USI I/O: {exc}")
        while True:
            try:
                return process.wait(timeout=self._timeouts.quit_ms / 1000)
            except subprocess.TimeoutExpired:
                with self._changed:
                    self._error("USI I/O: エンジンの終了を確認できません。")
                    self._transition(State.REAPING)

    def _reap_pipes(self, workers: list[PipeThread]) -> None:
        self._writes.put_nowait(None)
        # Give all three pipes one shared interval to drain normally after exit.
        deadline = perf_counter_ns() + min(_PIPE_DRAIN_MS, self._timeouts.quit_ms) * 1_000_000
        for worker in workers:
            worker.join(max(0, deadline - perf_counter_ns()) / 1e9)
        pending = [worker for worker in workers if worker.is_alive()]
        if not pending:
            return
        with self._changed:
            self._transition(State.REAPING)
            self._abort_io.set()
            self._error("USI I/O: エンジン終了後も通信が残ったため、入出力を取り消します。")
        # Cancellation is a request. Keep ownership until every thread actually exits.
        while pending:
            for worker in pending:
                try:
                    worker.cancel_io()
                except OSError as exc:
                    self._timeout_log(f"USI I/O: {exc}")
                worker.join(.05)
            pending = [worker for worker in pending if worker.is_alive()]

    def _check_deadline(self) -> bool:
        """Return True when the owner must terminate the child."""
        with self._changed:
            now = perf_counter_ns()
            if self._deadline is None or now < self._deadline:
                return False
            if (self._state is State.SEARCHING and self._active.cancellation is not None
                    and self._active.cancellation.is_set()):
                self._stop()
                return False
            if self._state is State.QUITTING:
                self._timeout_log("quit timeout. kill process.")
            elif self._state is State.AWAITING_SHUTDOWN:
                self._timeout_log("gameover 未送信: 回収期限までに GUI の終了指示が届きませんでした。")
            elif self._state is State.STOPPING:
                self._timeout_log("gameover 未送信: stop の応答期限までに bestmove を回収できませんでした。")
            self._error(f"USI timeout: {self._state.name}")
            if self._state is State.QUITTING:
                return True
            if self._state is State.SEARCHING and self._active.sent:
                self._stop()
            else:
                self._gameover = None
                self._quit()
            return False

    def _monitor(self, process: subprocess.Popen):
        while process.poll() is None:
            active = self._active
            if (self._state is State.SEARCHING and active is not None and active.dirty
                    and perf_counter_ns() >= active.next_publish_ns):
                self._publish_info(active)
            with self._changed:
                if self._kill or self._check_deadline():
                    return
                # Recheck promptly during exit, even if the pipe closes before the process.
                delay = .005 if self._state is State.QUITTING else .05
                if self._deadline is not None:
                    delay = min(delay, max(0, (self._deadline - perf_counter_ns()) / 1e9))
                if self._state is State.SEARCHING and self._active.dirty:
                    delay = min(delay, max(0, (self._active.next_publish_ns - perf_counter_ns()) / 1e9))
                self._changed.wait(delay)

    def _send(self, stream: BinaryIO, command: str):
        data = memoryview((command + "\n").encode(self._encoding))
        while data:
            if self._abort_io.is_set():
                raise OSError("USI write cancelled")
            size = stream.write(data)
            if not size:
                raise BrokenPipeError("USI write failed")
            data = data[size:]

    def _timeout_log(self, message: str):
        """Optional reporting for a shutdown deadline."""

    def _prepare(self):
        """Optional preflight on the owner thread."""

    def _check_handshake(self, declarations: tuple[str, ...]):
        """Optional file checks on the stdout reader, outside the shared lock."""

    def _check_ready(self):
        """Optional final verification on the stdout reader."""

    def _wire(self, direction: str, line: str, clock_ns: int):
        """Optional bounded logging, without any GUI callbacks."""

    def _prepare_search(self, active: _Search):
        """Prepare root-dependent validation before sending position."""

    def _accept_first_move(self, active: _Search, token: str) -> bool:
        return True

    def _accept_info(self, active: _Search, info) -> bool:
        return True

    def _reply_problem(self, active: _Search, reply) -> str | None:
        return None

    def _write(self, stream: BinaryIO):
        try:
            while (commands := self._writes.get()) is not None:
                for command in commands:
                    if self._abort_io.is_set():
                        return
                    if command.startswith("position "):
                        with self._changed:
                            active = self._active
                        if active is not None:
                            self._prepare_search(active)
                    if command.startswith("go "):
                        with self._changed:
                            if self._active is None or self._state not in (State.SEARCHING, State.STOPPING):
                                break
                            if self._state is State.STOPPING:
                                # Cancellation arrived before go. Do not start an obsolete search.
                                self._emit(Kind.STOPPED)
                                self._complete()
                                break
                            self._active.sending = True
                    if command == "stop":
                        with self._changed:
                            if self._state is not State.STOPPING:
                                continue
                            self._active.stop_in_flight = True
                    try:
                        self._send(stream, command)
                    except OSError as exc:
                        if command != "stop" and not command.startswith("gameover "):
                            raise
                        with self._changed:
                            self._error(f"USI I/O: {exc}")
                            if command == "stop":
                                self._active.stop_in_flight = False
                                self._gameover = None
                                self._quit()
                        continue
                    sent = perf_counter_ns()
                    self._wire(">", command, sent)
                    if command == "stop":
                        with self._changed:
                            if self._active is not None:
                                self._active.stop_in_flight = False
                                if self._state is State.STOPPING:
                                    self._transition(State.STOPPING, self._timeouts.stop_ms, at_ns=sent)
                            self._changed.notify_all()
                    if command == "usinewgame":
                        with self._changed:
                            if self._state is State.PREPARING:
                                self._transition(State.READY)
                                self._emit(Kind.READY)
                    elif command.startswith("go "):
                        with self._changed:
                            active = self._active
                            if active is None or self._state not in (State.SEARCHING, State.STOPPING):
                                continue
                            active.sent = True
                            self._emit(Kind.GO, sent, text=command)
                            if self._state is State.SEARCHING:
                                self._transition(State.SEARCHING, active.timeout_ms, at_ns=sent)
                            self._changed.notify_all()
        except (OSError, ValueError) as exc:
            self._io_failure(exc)

    def _io_failure(self, exc: Exception):
        with self._changed:
            self._error(f"USI I/O: {exc}")
            if self._state is State.STOPPING:
                self._timeout_log(f"gameover 未送信: {exc}")
                self._gameover = None
                self._quit()
            self._kill = True
            self._changed.notify_all()

    def _read(self, stream: BinaryIO, stderr: bool):
        try:
            for raw in _lines(stream, _MAX_STDERR if stderr else _MAX_LINE, self._abort_io):
                if self._abort_io.is_set():
                    return
                received = perf_counter_ns()
                if raw is None:
                    self._wire("oversized", "stderr" if stderr else "stdout", received)
                if raw is None and not stderr:
                    with self._changed:
                        self._oversized_stdout += 1
                        if self._active:
                            self._active.last_info = None
                    continue
                line = raw.decode(self._encoding, errors="replace") if raw is not None else "[oversized stderr]"
                if stderr:
                    if raw is not None:
                        self._wire("!", line, received)
                    with self._changed:
                        self._stderr.append(line)
                else:
                    if line.startswith("bestmove "):
                        # A reply may arrive before the stop write returns.
                        with self._changed:
                            self._changed.wait_for(
                                lambda: self._active is None or not self._active.stop_in_flight or self._kill)
                    self._wire("<", line, received)
                    self._receive(line, received)
        except (OSError, ValueError) as exc:
            self._io_failure(exc)
        finally:
            with self._changed:
                self._changed.notify_all()

    def _receive(self, line: str, received: int):
        response = USIParser.parse(line)
        if response.kind is ResponseKind.USI_OK and self.state is State.WAIT_USI_OK:
            self._check_handshake(tuple(self._declarations))
        elif response.kind is ResponseKind.READY_OK and self.state is State.WAIT_READY_OK:
            self._check_ready()
        with self._changed:
            if self._state is State.WAIT_USI_OK:
                if response.kind in (ResponseKind.ID, ResponseKind.OPTION):
                    if len(self._declarations) >= 256 or len(line) > 4096:
                        raise ValueError("Too many or oversized USI declarations")
                    self._declarations.append(line)
                elif response.kind is ResponseKind.USI_OK:
                    self._transition(State.CONFIGURING, self._timeouts.initialization_ms)
                    self._emit(Kind.USI_OK, received, declarations=tuple(self._declarations))
                    self._declarations.clear()
                return
            elif self._state is State.WAIT_READY_OK and response.kind is ResponseKind.READY_OK:
                self._writes.put_nowait(("usinewgame",))
                self._transition(State.PREPARING, self._timeouts.initialization_ms)
                return
            elif self._state in (State.SEARCHING, State.STOPPING):
                active = self._active
                if not active.sending:
                    return
                # The child can reply before the writer returns from the pipe write.
                self._changed.wait_for(lambda: active.sent or self._state not in (State.SEARCHING, State.STOPPING)
                                       or self._kill)
                if not active.sent or self._state not in (State.SEARCHING, State.STOPPING):
                    return
                if response.kind is not ResponseKind.BEST_MOVE and (
                        response.kind is not ResponseKind.INFO or self._state is not State.SEARCHING):
                    active.last_info = None
                    return
            else:
                return
        if response.kind is ResponseKind.BEST_MOVE:
            with active.info_lock, self._changed:
                if self._active is active and self._state in (State.SEARCHING, State.STOPPING):
                    self._bestmove(active, response.text, received)
            return
        self._info(active, response.text, received)

    def _info(self, active: _Search, text: str, received: int):
        with self._changed:
            self._info_count += 1
        with active.info_lock:
            active.last_info = text if len(text) <= MAX_SEARCH_INFO_BYTES else None
            if not active.buffer.offer(text, accepts_first_move=lambda token: self._accept_first_move(active, token)):
                self._flush(active, text)
            active.dirty = True
        if received >= active.next_publish_ns:
            self._publish_info(active)

    def _publish_info(self, active: _Search):
        # An infinite search can fall silent after a short burst of MultiPV rows.
        with active.info_lock:
            if not active.dirty:
                return
            self._flush(active)
            update = SearchUpdate(active.accumulator.snapshot())
            active.dirty = False
            active.next_publish_ns = perf_counter_ns() + _PUBLISH_NS
            with self._changed:
                if self._state is State.SEARCHING and self._active is active:
                    self._emit(Kind.INFO, update=update)

    def _flush(self, active: _Search, extra: str | None = None):
        batch = active.buffer.take()
        for text in batch if extra is None else (*batch, extra):
            info = USIParser.parse_info(text)
            if info is not None and self._accept_info(active, info):
                active.accumulator.update(info)

    def _bestmove(self, active: _Search, text: str, received: int):
        if self._deadline is not None and received >= self._deadline:
            if self._state is State.STOPPING:
                self._gameover = None
                self._timeout_log("gameover 未送信: stop の応答期限までに bestmove を回収できませんでした。")
                self._error("USI timeout: STOPPING")
                self._quit()
                return
            self._error(f"USI timeout: {self._state.name}")
        if self._state is State.STOPPING and self._failed and not self._closing:
            # A drained reply does not extend the original stop deadline.
            self._state = State.AWAITING_SHUTDOWN
            return
        if self._state is State.STOPPING and not self._failed:
            self._emit(Kind.STOPPED, received)
        elif not self._failed:
            reply = USIParser.parse_bestmove(text)
            if reply.kind is BestMoveKind.INVALID:
                self._error("Invalid bestmove response")
            elif problem := self._reply_problem(active, reply):
                self._error(problem)
            else:
                self._flush(active)
                update = SearchUpdate(active.accumulator.snapshot(reply, active.last_info), reply)
                self._emit(Kind.BESTMOVE, received, text=text, update=update)
        self._complete()

    def _complete(self):
        self._active = None
        self._transition(State.READY)
        if self._closing:
            self._quit()
        elif self._failed:
            self._transition(State.AWAITING_SHUTDOWN, self._timeouts.stop_ms)
