from collections.abc import Callable
from math import ceil
import os
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QMainWindow, QWidget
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


def show_before_engine_start(window: QMainWindow) -> None:
    """Complete the initial layout cleanup before a fixture starts engines synchronously."""
    window.show()
    # Qt can post DeferredDelete for a zero-duration geometry animation during show().
    # Dispatch only these finished animations, leaving unrelated events and workers alone.
    for animation in window.centralWidget().findChildren(QAbstractAnimation):
        if animation.state() == QAbstractAnimation.State.Stopped:
            QCoreApplication.sendPostedEvents(animation, QEvent.Type.DeferredDelete)


def destroy_widgets(*widgets: QWidget) -> None:
    # Call after close() has completed and the fixture's workers have stopped.
    for widget in widgets:
        if not isValid(widget):
            continue
        widget.deleteLater()
        QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
        if isValid(widget):
            raise AssertionError(f"{type(widget).__name__} was not destroyed")


def capture_wdl_screenshot(widget: QWidget, name: str) -> None:
    if (directory := os.environ.get("ROKU_WDL_SCREENSHOT_DIR")) is not None:
        path = Path(directory) / f"{name}.png"
        run_events_for(30)
        pixmap = widget.grab()
        if pixmap.isNull() or not pixmap.save(str(path)):
            raise AssertionError(f"スクリーンショットを保存できません: {path}")


def wait_for_transport_event(transport, kind, seconds=2):
    """Observe a real queued notification without running the GUI event loop."""
    with transport._changed:
        return transport._changed.wait_for(
            lambda: any(event.kind is kind for event in transport._events), seconds)
