"""Engine ownership and delivery at the analysis controller boundary."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, current_thread, enumerate as threads
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from qt_test_support import wait_for_qt, wait_for_transport_event
from source.controller.analysis_controller import AnalysisController, AnalysisEngine, AnalysisState
from source.engine.engine_transport import AnalysisTransport
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.usi_transport import Kind, SearchKey
from test_analysis_controller import FIXTURE, MULTIPV, target


class AnalysisTransportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "commands.txt"
        self.gate = self.root / "gate"
        self.engine = AnalysisEngine(sys._base_executable, ("-u", str(FIXTURE), str(self.log),
                                                           str(self.gate), "normal", MULTIPV))
        self.controller = AnalysisController(debounce_ms=0)
        self.addCleanup(self.close)

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=6), (self.controller.state, self.controller.error))

    def close(self):
        self.gate.touch()
        self.controller.close()
        self.wait(lambda: not self.controller.busy)

    def test_close_during_preflight_reaps_before_reopening(self):
        entered, release = Event(), Event()
        observed = []

        def prepare(transport):
            observed.append(current_thread())
            entered.set()
            release.wait(5)

        with patch.object(AnalysisTransport, "_prepare", prepare):
            self.assertTrue(self.controller.open(self.engine, target(0)))
            worker = self.controller._worker
            self.assertEqual(worker.thread(), self.app.thread())
            transport = worker._transport
            try:
                self.assertTrue(entered.wait(2))
                self.assertIsNot(observed[0], current_thread())
                self.controller.close()
                self.assertTrue(self.controller.busy)
                self.assertFalse(self.controller.open(self.engine, target(1)))
            finally:
                release.set()
            self.wait(lambda: not self.controller.busy)
        self.assertTrue(transport.reaped)
        self.assertIsNone(transport.process_id)
        self.assertFalse(any(t.name.startswith(f"usi-{transport.generation}-") for t in threads()))
        self.assertTrue(self.controller.open(self.engine, target(1)))
        self.wait(lambda: self.controller.state is AnalysisState.COMPLETE)
        self.assertGreater(self.controller.result().request.engine_generation, transport.generation)

    def test_close_from_starting_notification_reaps_without_dispatch(self):
        def close_on_start(state):
            if state is AnalysisState.STARTING:
                self.controller.close()

        self.controller.state_changed.connect(close_on_start)
        self.assertTrue(self.controller.open(self.engine, target(0)))
        self.wait(lambda: not self.controller.busy)
        self.assertIs(self.controller.state, AnalysisState.IDLE)
        self.assertIsNone(self.controller.result())
        self.assertFalse(self.log.exists() and "go " in self.log.read_text())

    def test_infinite_burst_delivers_each_candidate_without_another_line(self):
        settings = AnalysisSearchSettings(AnalysisSearchMode.INFINITE, multipv=3)
        self.assertTrue(self.controller.open(self.engine, target(0), settings=settings))
        self.wait(lambda: self.controller.result() is not None and
                  len(self.controller.result().update.snapshot.candidates) == 3)
        self.assertIsNone(self.controller.result().update.reply)
        self.assertIs(self.controller.state, AnalysisState.SEARCHING)
        self.controller.stop()
        self.wait(lambda: self.controller.state is AnalysisState.STOPPED)
        self.assertEqual(self.log.read_text().splitlines().count("stop"), 1)

    def test_queued_result_after_retarget_is_not_committed(self):
        results = []
        self.controller.search_completed.connect(results.append)
        # The GUI may process a fast reply in the same event-loop slice as startup.
        # Hold only the first bestmove until the test can observe it before delivery.
        engine = AnalysisEngine(sys._base_executable, ("-u", str(FIXTURE), str(self.log),
                                                       str(self.gate), "race", MULTIPV))
        self.assertTrue(self.controller.open(engine, target(0)))
        self.wait(lambda: self.controller.state is AnalysisState.SEARCHING)
        transport = self.controller._worker._transport
        self.gate.touch()
        self.assertTrue(wait_for_transport_event(transport, Kind.BESTMOVE, 3))
        first = self.controller.result().request
        self.assertIsNotNone(transport.pending_result(SearchKey(first.engine_generation, first.session_id,
                                                               first.search_id)))
        for ply in (1, 3, 12, 13):
            self.controller.set_target(target(ply))
        self.assertIsNone(self.controller.result())
        self.wait(lambda: self.controller.state is AnalysisState.COMPLETE)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].update.snapshot.context.analysis_position_id, target(13).position_id)
        self.assertEqual(results[0].update.snapshot.context.confirmed_plies, 13)
        self.assertEqual(self.log.read_text().splitlines().count("usi"), 1)
        self.assertEqual([line for line in self.log.read_text().splitlines() if line.startswith("position ")],
                         [target(0).position_command, target(13).position_command])
