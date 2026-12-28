"""Production match adapter, including delivery while the Qt event loop is suspended."""

from functools import partial
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, current_thread, enumerate as threads
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QSettings
from shiboken6 import isValid
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, wait_for_qt, wait_for_transport_event
from source.controller.match_controller import EndReason, GameState
from source.engine.ai_worker import AIWorker
from source.engine.match_transport import MatchTransport
from source.engine.search_limits import SearchMode, SearchSettings
from source.engine.usi_transport import Kind, SearchKey, State
from source.gui.main_window import MainWindow


class MatchTransportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.gate = self.root / "release"
        self.window = MainWindow(kifu_settings=QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat))
        self.window.show()
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.addCleanup(self.close)
        fixture = Path(__file__).parent / "fixtures" / "usi_engine.py"
        factory = partial(AIWorker, arguments=("-u", str(fixture), "gated_move", str(self.gate)))
        hook = patch("source.controller.game_controller.AIWorker", factory)
        hook.start()
        self.addCleanup(hook.stop)

    def close(self):
        self.gate.touch()
        self.window.close()
        self.assertTrue(wait_for_qt(lambda: not self.window.isVisible() and not self.game._engines, seconds=6))
        destroy_widgets(self.window, self.window.debug_window)

    def start(self, **settings):
        self.game.new_game_from_settings({
            "black_player": "AI", "white_player": "Human", "black_engine_path": sys._base_executable,
            "time_mode": "none", "show_game_result": False, **settings,
        })
        return self.game.black_player._worker

    def test_match_does_not_start_qprocess_and_reaps_its_python_threads(self):
        with patch.object(AIWorker, "start_analysis", side_effect=AssertionError("Qt process entry")):
            worker = self.start()
            self.assertEqual(worker.thread(), self.app.thread())
            self.assertTrue(wait_for_qt(lambda: worker._transport.state is State.SEARCHING, seconds=5))
            transport = worker._transport
            self.gate.touch()
            self.assertTrue(wait_for_qt(lambda: self.match.state == GameState.WAIT_HUMAN, seconds=5))
            self.game.interrupt_match()
            self.assertTrue(wait_for_qt(lambda: not self.game._engines, seconds=5))
            self.assertTrue(transport.reaped)
            self.assertFalse(isValid(worker._poll_timer) and worker._poll_timer.isActive())
            self.assertFalse(any(t.name.startswith(f"usi-{transport.generation}-") for t in threads()))

    def test_close_during_launch_returns_before_owner_can_finish(self):
        entered, release = Event(), Event()
        prepare = MatchTransport._prepare

        def gate(transport):
            self.assertIsNot(current_thread(), gui)
            entered.set()
            release.wait(5)
            prepare(transport)

        gui = current_thread()
        with patch.object(MatchTransport, "_prepare", gate):
            worker = self.start()
            try:
                self.assertTrue(entered.wait(2))
                self.window.close()
                self.assertTrue(self.game.black_player.is_busy)
                self.assertTrue(worker._transport.cancelled.is_set())
            finally:
                release.set()
            self.assertTrue(wait_for_qt(lambda: not self.game._engines, seconds=5))
            self.assertIsNone(worker._transport.process_id)
            self.assertTrue(worker._transport.reaped)

    def test_queued_result_uses_receipt_for_timeout_and_increment(self):
        for received_ms in (124, 125, 126):
            with self.subTest(received_ms=received_ms):
                self.gate.unlink(missing_ok=True)
                now = Mock(return_value=10.0)
                receive = MatchTransport._receive

                def stamp(transport, line, received, clock_ns):
                    if line.startswith("bestmove "):
                        received = 10_000_000_000 + received_ms * 1_000_000
                    receive(transport, line, received, clock_ns)

                with (patch("source.controller.match_clock.time", SimpleNamespace(monotonic=now)),
                      patch.object(MatchTransport, "_receive", stamp)):
                    worker = self.start(time_mode="increment", lose_on_time=True,
                                        black_increment_ms=125, white_increment_ms=500,
                                        black_search_settings=SearchSettings(SearchMode.MOVETIME, 300))
                    self.window.clock_timer.stop()
                    self.assertTrue(wait_for_qt(lambda: self.match.state == GameState.WAIT_AI, seconds=5))
                    transport = worker._transport
                    self.gate.touch()
                    self.assertTrue(wait_for_transport_event(transport, Kind.BESTMOVE))
                    request = self.match._active_search
                    for key in (SearchKey(transport.generation + 1, request.match_id, request.search_id),
                                SearchKey(transport.generation, request.match_id + 1, request.search_id),
                                SearchKey(transport.generation, request.match_id, request.search_id + 1)):
                        self.assertIsNone(transport.pending_result(key))
                    now.return_value = 10.5
                    self.assertEqual(self.game.check_timeout(), received_ms > 125)
                    if received_ms > 125:
                        self.assertEqual(self.match.result.reason, EndReason.TIMEOUT)
                        self.assertFalse(self.match.position.move_history)
                    else:
                        self.assertTrue(wait_for_qt(lambda: self.match.state == GameState.WAIT_HUMAN, seconds=5))
                        self.assertEqual(self.match.match_clock.remaining_ms["black"], 125 - received_ms)
                        self.assertEqual(len(self.match.position.move_history), 1)
                        self.game.interrupt_match()
                    self.assertTrue(wait_for_qt(lambda: not self.game._engines, seconds=5))
