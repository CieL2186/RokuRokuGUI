from threading import Event, Thread
import unittest

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import isValid

from qt_test_support import destroy_widgets, wait_for_qt


class QtTestSupportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_wait_dispatches_a_timer_and_allows_a_python_worker_to_finish(self):
        start = Event()
        done = Event()

        def work():
            if start.wait(1):
                done.set()

        worker = Thread(target=work)
        worker.start()
        self.addCleanup(worker.join, 1)
        QTimer.singleShot(0, start.set)
        self.assertTrue(wait_for_qt(done.is_set, seconds=1))

    def test_wait_returns_false_when_the_deadline_expires(self):
        self.assertFalse(wait_for_qt(lambda: False, seconds=.02))

    def test_wait_propagates_predicate_errors_after_pumping_events(self):
        timer_fired = Event()
        QTimer.singleShot(0, timer_fired.set)

        def condition():
            if timer_fired.is_set():
                raise ValueError("predicate error")
            return False

        with self.assertRaisesRegex(ValueError, "predicate error"):
            wait_for_qt(condition, seconds=1)

    def test_destroy_dispatches_deferred_deletes_only_for_owned_widgets(self):
        window = QWidget()
        child = QWidget(window)
        other = QWidget()
        self.addCleanup(destroy_widgets, window, other)
        destroyed = Event()
        window.destroyed.connect(destroyed.set)
        other.deleteLater()

        destroy_widgets(window, child)

        self.assertTrue(destroyed.is_set())
        self.assertFalse(isValid(window))
        self.assertFalse(isValid(child))
        self.assertTrue(isValid(other))
