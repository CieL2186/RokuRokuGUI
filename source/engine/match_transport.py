"""Match-specific preflight and logging. No QObject is passed to the transport."""

from collections import deque
from threading import Event, Lock

from source.debug_log import DebugLogInbox, LogContext, LogDirection, LogKind
from source.engine.engine_transport import EngineTransport
from source.engine.usi_parser import ResponseKind, USIParser
from source.engine.usi_transport import Timeouts


class MatchTransport(EngineTransport):
    def __init__(self, path, arguments, *, generation: int, side: str, timeouts: Timeouts, cancelled: Event, manifest,
                 inbox: DebugLogInbox | None, context: LogContext | None, legacy: bool):
        super().__init__(path, arguments, generation=generation, side=side, timeouts=timeouts,
                         cancelled=cancelled, identify_files=manifest is not None, multipv=manifest is not None)
        self.manifest = manifest
        self.problem = ""
        self.inbox = inbox
        self.context = context
        self.search_context = None
        self.legacy = legacy
        self._messages = deque(maxlen=128)
        self._log_lock = Lock()
        self._first_info = True
        self.response_timeout_ms = None
        self._sent_gameover = False

    def _timeout_log(self, message: str):
        self._log(message)

    def _send(self, stream, command):
        super()._send(stream, command)
        if command.startswith("gameover "):
            self._sent_gameover = True

    def _finish(self, code):
        if self._gameover and not self._sent_gameover:
            self._log("gameover 未送信: エンジンが終了しました。")
        super()._finish(code)

    def _check_handshake(self, declarations):
        super()._check_handshake(declarations)
        if self.manifest is not None and not self.cancelled.is_set():
            self.problem = self.handshake.experimental_problem(
                self.manifest, self.files, self._path, self.cancelled)

    def take_messages(self, limit=8):
        with self._log_lock:
            return tuple(self._messages.popleft() for _ in range(min(limit, len(self._messages))))

    def _log(self, text):
        if self.legacy:
            with self._log_lock:
                self._messages.append(text)

    def _wire(self, direction: str, line: str, clock_ns: int):
        capture = self.inbox.capture_token if self.inbox is not None else None
        if not (capture and capture[0]):
            if not self.legacy or (direction == "<" and not self._first_info and line.startswith("info ")):
                return
        context = self.context
        if direction == "oversized":
            limit = 256 * 1024 if line == "stdout" else 64 * 1024
            text = f"USI {line}: 上限 {limit} バイトを超えた行を除外しました。"
            self._log(text)
            if capture and capture[0] and context is not None:
                self.inbox.post(LogKind.OVERSIZED, text, context, capture=capture, observed_ns=clock_ns)
            return
        kind = LogKind.ENGINE
        if direction == ">":
            log_direction = LogDirection.SEND
            if line.startswith(("position ", "go ")):
                context = self.search_context
                kind = LogKind.POSITION if line.startswith("position ") else LogKind.GO
            elif line == "stop":
                context = self.search_context
                kind = LogKind.ENDED
            elif line in ("usi", "isready", "usinewgame", "quit") or line.startswith("gameover "):
                kind = LogKind.PROTOCOL
            if line.startswith("position "):
                self._first_info = True
        elif direction == "<":
            log_direction = LogDirection.RECEIVE
            # The reader will parse the message for the search. For the log we
            # only need the command, and most traffic is ordinary info lines.
            response_kind = ResponseKind.INFO if line.startswith("info ") else USIParser.parse(line).kind
            if response_kind in (ResponseKind.INFO, ResponseKind.BEST_MOVE):
                context = self.search_context
                kind = LogKind.INFO if response_kind is ResponseKind.INFO else LogKind.BESTMOVE
            elif response_kind in (ResponseKind.ID, ResponseKind.USI_OK, ResponseKind.READY_OK):
                kind = LogKind.PROTOCOL
        else:
            log_direction = LogDirection.STDERR
            context = self.search_context or self.context

        if kind is not LogKind.INFO or self._first_info:
            self._log(f"{direction} {line}")
            if kind is LogKind.INFO:
                self._first_info = False
        if capture and capture[0] and context is not None:
            self.inbox.post(kind, line, context, log_direction, capture=capture, observed_ns=clock_ns)
        if kind is LogKind.GO and self.response_timeout_ms is not None:
            self._log(f"探索応答期限: go 送信から {self.response_timeout_ms} ms")
