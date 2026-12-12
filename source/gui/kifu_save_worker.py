"""Publish a frozen KI2 plan and deliver its outcome on the GUI thread."""

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event

from PySide6.QtCore import QObject, QTimer, Signal

from source.kifu.ki2_writer import Ki2OmissionApproval, Ki2SavePlan, Ki2SaveResult, save_ki2


class KifuSaveWorker(QObject):
    completed = Signal(object, object)  # result, error

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ki2-save")
        self._future: Future[Ki2SaveResult] | None = None
        self._cancel = Event()
        self._closed = False
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self._poll)

    @property
    def busy(self) -> bool:
        return self._future is not None

    def submit(self, plan: Ki2SavePlan, approval: Ki2OmissionApproval | None) -> bool:
        if self.busy or self._closed:
            return False
        self._cancel.clear()
        self._future = self._executor.submit(save_ki2, plan, approval=approval, cancelled=self._cancel.is_set)
        self._timer.start()
        return True

    def cancel(self) -> None:
        self._cancel.set()

    def shutdown(self) -> None:
        if not self._closed:
            self._closed = True
            self.cancel()
            self._executor.shutdown(wait=False)

    def _poll(self) -> None:
        future = self._future
        if future is None or not future.done():
            return
        self._future = None
        self._timer.stop()
        # A request that published successfully stays successful even if cancelled afterwards.
        try:
            result = future.result()
        except Exception as exc:
            self.completed.emit(None, exc)
        else:
            self.completed.emit(result, None)
