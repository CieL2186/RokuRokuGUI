from collections.abc import Callable
from math import ceil
from time import monotonic

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid


def run_events_for(milliseconds: int) -> None:
    # The PySide6 binding for exec() lets worker threads acquire the GIL.
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.timeout.connect(loop.quit)
    timer.start(milliseconds)
    loop.exec()
    timer.stop()


def wait_for_qt(predicate: Callable[[], bool], *, seconds: float) -> bool:
    deadline = monotonic() + seconds
    while not predicate():
        remaining_ms = ceil((deadline - monotonic()) * 1000)
        if remaining_ms <= 0:
            return False
        run_events_for(min(5, remaining_ms))
    return True


def destroy_widgets(*widgets: QWidget) -> None:
    # Call after close() has completed and the fixture's workers have stopped.
    for widget in widgets:
        if not isValid(widget):
            continue
        widget.deleteLater()
        QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
        if isValid(widget):
            raise AssertionError(f"{type(widget).__name__} was not destroyed")
