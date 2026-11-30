from __future__ import annotations

import locale
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, Signal, SignalInstance, Slot


class USIProcess(QObject):
    started = Signal()
    stdout_line = Signal(str)
    stderr_line = Signal(str)
    error = Signal(str)
    finished = Signal(int, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._process = QProcess(self)
        self._stdout = bytearray()
        self._stderr = bytearray()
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
        engine_file = Path(engine_path).absolute()
        self._process.setWorkingDirectory(str(engine_file.parent))
        self._process.start(str(engine_file), list(arguments))

    def send_line(self, line: str) -> bool:
        data = (line + "\n").encode(self._encoding)
        return self._process.write(data) == len(data)

    def kill(self) -> None:
        self._process.kill()

    def _receive(self, data: bytes, buffer: bytearray, signal: SignalInstance) -> None:
        buffer.extend(data)
        lines = buffer.split(b"\n")
        buffer[:] = lines.pop()
        for line in lines:
            signal.emit(line.rstrip(b"\r").decode(self._encoding, errors="replace"))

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
        self.finished.emit(exit_code, status)
