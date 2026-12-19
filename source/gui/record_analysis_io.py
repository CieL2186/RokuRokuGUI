"""Run one analysis archive operation at a time, independently of KI2 I/O."""

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, Qt, Signal, Slot

from source.kifu.file_identity import OverwriteTarget
from source.kifu.record_analysis_file import RecordAnalysisArchive, load_record_analysis, save_record_analysis
from source.kifu.replay import PreparedReplay, ReplayCancelled


class RecordAnalysisIO(QObject):
    completed = Signal(str, object, object, object)  # operation, path, archive, error
    _done = Signal()

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="record-analysis-io")
        self._future: Future | None = None
        self._cancel = Event()
        self._operation = ""
        self._path: Path | None = None
        self._save: RecordAnalysisArchive | None = None
        self._done.connect(self._receive, Qt.ConnectionType.QueuedConnection)

    @property
    def busy(self) -> bool:
        return self._future is not None

    def load(self, path: Path, replay: PreparedReplay) -> None:
        self._submit("load", path, load_record_analysis, replay)

    def save(self, path: Path, archive: RecordAnalysisArchive, expected: OverwriteTarget | None) -> None:
        self._save = archive
        self._submit("save", path, save_record_analysis, archive, expected)

    def _submit(self, operation: str, path: Path, worker, *args) -> None:
        assert not self.busy
        self._cancel = Event()
        self._operation, self._path = operation, path
        self._future = self._executor.submit(worker, path, *args, cancelled=self._cancel)
        self._future.add_done_callback(lambda _: self._done.emit())

    def cancel(self) -> None:
        self._cancel.set()

    def shutdown(self) -> None:
        self.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)

    @Slot()
    def _receive(self) -> None:
        future, self._future = self._future, None
        assert future is not None
        archive, self._save = self._save, None
        error = None
        try:
            result = future.result()
            if self._operation == "load":
                if self._cancel.is_set():
                    raise ReplayCancelled
                archive = result
        except Exception as exc:
            archive, error = None, exc
        self.completed.emit(self._operation, self._path, archive, error)
