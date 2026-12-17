"""Bound background replay preparation and deliver results on the GUI thread."""

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, QTimer, Signal

from source.kifu.replay import PreparedReplay, ReplaySource, prepare_replay
from source.kifu.ki2_reader import load_ki2
from source.kifu.placement_file import PLACEMENT_SUFFIX, load_placement_file


def _load_and_prepare(path: Path, cancel: Event) -> PreparedReplay:
    if path.suffix.casefold() == PLACEMENT_SUFFIX:
        loaded = load_placement_file(path, cancelled=cancel.is_set)
    else:
        loaded = load_ki2(path, cancelled=cancel.is_set)
    return prepare_replay(loaded, cancelled=cancel.is_set)


class ReplayPreparation(QObject):
    completed = Signal(object, object, object)  # request ID, prepared replay, error
    busy_changed = Signal()

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ki2-replay")
        self._active: tuple[int, Event, Future[PreparedReplay]] | None = None
        self._pending: tuple[int, ReplaySource | Path] | None = None
        self._closed = False
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self._poll)

    @property
    def busy(self) -> bool:
        return self._active is not None

    def prepare(self, request_id: int, source: ReplaySource | Path) -> None:
        if self._closed:
            return
        self.cancel()
        if self._active is None:
            self._start(request_id, source)
        else:
            self._pending = request_id, source

    def _start(self, request_id: int, source: ReplaySource | Path) -> None:
        cancelled = Event()
        if isinstance(source, Path):
            future = self._executor.submit(_load_and_prepare, source, cancelled)
        else:
            future = self._executor.submit(prepare_replay, source, cancelled=cancelled.is_set)
        self._active = request_id, cancelled, future
        self._timer.start()
        self.busy_changed.emit()

    def cancel(self) -> None:
        self._pending = None
        if self._active is not None:
            self._active[1].set()

    def shutdown(self) -> None:
        if not self._closed:
            self.cancel()
            self._closed = True
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _poll(self) -> None:
        if self._active is None:
            self._timer.stop()
            return
        request_id, cancelled, future = self._active
        if not future.done():
            return
        self._active = None
        self._timer.stop()
        if cancelled.is_set():
            if self._pending is not None:
                pending, self._pending = self._pending, None
                self._start(*pending)
            else:
                self.busy_changed.emit()
            return
        try:
            prepared = future.result()
        except Exception as exc:
            self.completed.emit(request_id, None, exc)
        else:
            self.completed.emit(request_id, prepared, None)
        self.busy_changed.emit()
