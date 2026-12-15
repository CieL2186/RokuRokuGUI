from __future__ import annotations

import locale
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, Signal, SignalInstance, Slot


STDOUT_LINE_LIMIT = 256 * 1024
STDERR_LINE_LIMIT = 64 * 1024


class USIProcess(QObject):
    started = Signal()
    stdout_line = Signal(str)
    stderr_line = Signal(str)
    oversized_line = Signal(str, int)
    error = Signal(str)
    finished = Signal(int, object)

    def __init__(self, parent: QObject | None = None, *, stdout_limit: int = STDOUT_LINE_LIMIT,
                 stderr_limit: int = STDERR_LINE_LIMIT) -> None:
        super().__init__(parent)
        if min(stdout_limit, stderr_limit) < 1:
            raise ValueError("USI line limits must be positive")
        self._process = QProcess(self)
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._line_limits = {"stdout": stdout_limit, "stderr": stderr_limit}
        self._discarding: set[str] = set()
        self._encoding = locale.getpreferredencoding(False)
        self._process.started.connect(self.started)
        self._process.readyReadStandardOutput.connect(self._read_stdout)
        self._process.readyReadStandardError.connect(self._read_stderr)
        self._process.errorOccurred.connect(self._on_error)
        self._process.finished.connect(self._on_finished)

    @property
    def is_running(self) -> bool:
        return self._process.state() != QProcess.ProcessState.NotRunning

    @property
    def process_id(self) -> int:
        return self._process.processId()

    def start(self, engine_path: str, arguments: tuple[str, ...] = ()) -> None:
        self._stdout.clear()
        self._stderr.clear()
        self._discarding.clear()
        engine_file = Path(engine_path).absolute()
        self._process.setWorkingDirectory(str(engine_file.parent))
        self._process.start(str(engine_file), list(arguments))

    def send_line(self, line: str) -> bool:
        data = (line + "\n").encode(self._encoding)
        return self._process.write(data) == len(data)

    def kill(self) -> None:
        self._process.kill()

    def _receive(self, data: bytes, buffer: bytearray, signal: SignalInstance) -> None:
        channel = "stdout" if buffer is self._stdout else "stderr"
        limit = self._line_limits[channel]
        offset = 0
        while offset < len(data):
            newline = data.find(b"\n", offset)
            end = len(data) if newline < 0 else newline
            if channel not in self._discarding:
                if len(buffer) + end - offset > limit:
                    buffer.clear()
                    self._discarding.add(channel)
                    self.oversized_line.emit(channel, limit)
                else:
                    buffer.extend(data[offset:end])
                    if newline >= 0:
                        line = buffer.rstrip(b"\r").decode(self._encoding, errors="replace")
                        buffer.clear()
                        signal.emit(line)
            if newline < 0:
                break
            self._discarding.discard(channel)
            offset = newline + 1

    @Slot()
    def _read_stdout(self) -> None:
        self._receive(bytes(self._process.readAllStandardOutput()), self._stdout, self.stdout_line)

    @Slot()
    def _read_stderr(self) -> None:
        self._receive(bytes(self._process.readAllStandardError()), self._stderr, self.stderr_line)

    @Slot(QProcess.ProcessError)
    def _on_error(self, error: QProcess.ProcessError) -> None:
        self.error.emit(f"{error.name}: {self._process.errorString()}")

    @Slot(int, QProcess.ExitStatus)
    def _on_finished(self, exit_code: int, status: QProcess.ExitStatus) -> None:
        self._read_stdout()
        self._read_stderr()
        if self._stderr:
            self.stderr_line.emit(self._stderr.decode(self._encoding, errors="replace"))
        self._stdout.clear()
        self._stderr.clear()
        self._discarding.clear()
        self.finished.emit(exit_code, status)
