from collections.abc import Callable
from math import ceil
import os
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QEventLoop, QTimer, QTimerEvent, Qt
from PySide6.QtWidgets import QMainWindow, QWidget
from shiboken6 import isValid


class _TimedLoop(QEventLoop):
    """Use a precise QObject timer without creating a signal connection per wait."""

    def timerEvent(self, event: QTimerEvent) -> None:
        if event.timerId() == self.timer_id:
            self.quit()
        else:
            super().timerEvent(event)


def run_events_for(milliseconds: int) -> None:
    # The PySide6 binding for exec() lets worker threads acquire the GIL.
    loop = _TimedLoop()
    loop.timer_id = loop.startTimer(milliseconds, Qt.TimerType.PreciseTimer)
    if not loop.timer_id:
        raise RuntimeError("Could not start the Qt wait timer")
    try:
        loop.exec()
    finally:
        loop.killTimer(loop.timer_id)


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


def destroy_main_window(window: QMainWindow) -> None:
    """Release an owned test window only after its normal close path has completed."""
    debug = window.debug_window
    if not window._closing_window or window.isVisible():
        raise AssertionError("MainWindow close is incomplete")
    if window.controller._engines or window.analysis_controller.busy or window.record_analysis_controller.busy:
        raise AssertionError("MainWindow still owns an engine")

    # Queued save notifications and close retries can outlive the hide event.
    def stopped():
        return not any(t.isActive() for root in (window, debug) for t in root.findChildren(QTimer))

    if not wait_for_qt(stopped, seconds=5):
        raise AssertionError("A window timer is still active")
    destroy_widgets(window, debug)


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
