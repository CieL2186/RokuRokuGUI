from functools import partial
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QObject, QThread, Signal
from PySide6.QtWidgets import QApplication

from source.controller.game_controller import AIPlayer
from source.controller.match_controller import SearchRequest
from source.engine.ai_worker import AIWorker, EngineSearch, EngineState, EngineTimeouts
from source.engine.usi_process import USIProcess
from source.gui.main_window import MainWindow


FIXTURE = Path(__file__).parent / "fixtures" / "usi_engine.py"
PYTHON = sys._base_executable
FIRST = EngineSearch(SearchRequest(1, 1, "black"), "position startpos")
SECOND = EngineSearch(SearchRequest(1, 2, "black"), "position startpos moves K*6f")


class WorkerCommands(QObject):
    search = Signal(object)
    stop = Signal()
    shutdown = Signal()


class EngineCommunicationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def wait_until(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.app.processEvents()
        self.assertTrue(predicate(), "Expected Qt event did not arrive")

    def test_player_keeps_references_until_worker_thread_joins(self):
        player = AIPlayer("black", "engine")
        old_thread = Mock(spec=QThread)
        old_thread.wait.side_effect = [False, True]
        worker = Mock(spec=AIWorker)
        reaper = Mock()
        player._thread = old_thread
        player._worker = worker
        player._pending_request = SECOND.request

        with patch.object(player, "start_turn") as start_turn:
            player._finish_thread(old_thread, reaper)
            self.assertIs(player._thread, old_thread)
            self.assertIs(player._worker, worker)
            self.assertIs(player._pending_request, SECOND.request)
            reaper.start.assert_called_once_with()
            old_thread.wait.assert_called_once_with(0)
            old_thread.deleteLater.assert_not_called()
            start_turn.assert_not_called()

            def start_pending(request):
                self.assertIsNone(player._thread)
                self.assertIsNone(player._worker)
                self.assertIsNone(player._pending_request)
                old_thread.deleteLater.assert_called_once_with()

            start_turn.side_effect = start_pending
            player._finish_thread(old_thread, reaper)
            start_turn.assert_called_once_with(SECOND.request)
            reaper.deleteLater.assert_called_once_with()
            self.assertEqual(old_thread.wait.call_count, 2)
            old_thread.wait.assert_called_with(0)

    def test_stale_reaper_cannot_clear_next_search(self):
        player = AIPlayer("black", "engine")
        old_thread = Mock(spec=QThread)
        new_thread = Mock(spec=QThread)
        new_worker = Mock(spec=AIWorker)
        stale_reaper = Mock()
        player._thread = new_thread
        player._worker = new_worker

        player._finish_thread(old_thread, stale_reaper)

        self.assertIs(player._thread, new_thread)
        self.assertIs(player._worker, new_worker)
        old_thread.wait.assert_not_called()
        old_thread.deleteLater.assert_not_called()
        new_thread.wait.assert_not_called()
        stale_reaper.deleteLater.assert_called_once_with()

    def start_worker(self, mode="normal", *, engine_path=PYTHON, **timeout_options):
        defaults = {"initialization_ms": 800, "search_ms": 300, "stop_ms": 150, "quit_ms": 150}
        worker = AIWorker(
            "black",
            engine_path,
            arguments=("-u", str(FIXTURE), mode),
            timeouts=EngineTimeouts(**(defaults | timeout_options)),
        )
        thread = QThread()
        commands = WorkerCommands()
        self.pids = []
        self.moves = []
        self.errors = []
        self.stopped = []
        self.rejected = []
        self.info = []
        self.logs = []
        self.completion = []
        worker.moveToThread(thread)
        thread.started.connect(worker.start)
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        commands.search.connect(worker.search)
        commands.stop.connect(worker.stop_search)
        commands.shutdown.connect(worker.shutdown)
        worker.ready.connect(self.pids.append)
        worker.move_ready.connect(lambda request, move: self.moves.append((request, move.to_usi())))
        worker.error.connect(lambda request, error: self.errors.append((request, error)))
        worker.search_stopped.connect(self.stopped.append)
        worker.search_rejected.connect(lambda request, error: self.rejected.append(request))
        worker.info.connect(lambda request, line: self.info.append((request, line)))
        worker.debug_log.connect(self.logs.append)
        worker.finished.connect(
            lambda: self.completion.append((worker.state, worker._process.is_running))
        )
        self.addCleanup(self.stop_worker, commands, thread)
        thread.start()
        return commands, thread

    def stop_worker(self, commands, thread):
        if not thread.isFinished():
            commands.shutdown.emit()
            self.wait_until(thread.isFinished)
        self.assertEqual(self.completion, [(EngineState.FINISHED, False)])

    def test_two_searches_reuse_pid_and_decode_split_lines(self):
        commands, _ = self.start_worker()
        self.wait_until(lambda: len(self.pids) == 1)
        commands.search.emit(FIRST)
        self.wait_until(lambda: len(self.moves) == 1)
        commands.search.emit(SECOND)
        self.wait_until(lambda: len(self.moves) == 2)
        self.assertEqual(self.moves, [(FIRST.request, "K*6f"), (SECOND.request, "K*6a")])
        self.assertIn(f"[black] < id name test-engine-{self.pids[0]}", self.logs)
        self.assertEqual(self.logs.count("[black] > usi"), 1)
        self.assertEqual(self.logs.count("[black] > isready"), 1)
        self.assertEqual(self.logs.count("[black] > usinewgame"), 1)
        self.assertEqual(self.logs.count("[black] ! bestmove K*1f"), 2)
        self.assertIn((FIRST.request, "depth 1"), self.info)
        self.assertIn((SECOND.request, "depth 1"), self.info)
        for search in (FIRST, SECOND):
            self.assertIn((search.request, f"string searching go depth 1 pid={self.pids[0]}"), self.info)
        self.assertEqual(self.errors, [])

    def test_buffer_keeps_split_utf8_and_crlf_and_emits_multiple_lines(self):
        process = USIProcess()
        process._encoding = "utf-8"
        lines = []
        process.stdout_line.connect(lines.append)
        data = "info string 評価\r\nreadyok\npart".encode("utf-8")
        split = len(b"info string ") + 1
        process._receive(data[:split], process._stdout, process.stdout_line)
        self.assertEqual(lines, [])
        process._receive(data[split:], process._stdout, process.stdout_line)
        self.assertEqual(lines, ["info string 評価", "readyok"])
        process._receive(b"ial\n", process._stdout, process.stdout_line)
        self.assertEqual(lines[-1], "partial")

    def test_stop_drains_old_bestmove_before_reusing_process(self):
        commands, _ = self.start_worker("hold", search_ms=None)
        self.wait_until(lambda: bool(self.pids))
        commands.search.emit(FIRST)
        self.wait_until(lambda: bool(self.info))
        commands.stop.emit()
        commands.search.emit(SECOND)
        self.wait_until(lambda: bool(self.stopped))
        self.assertEqual(self.stopped, [FIRST.request])
        self.assertEqual(self.rejected, [SECOND.request])
        self.assertEqual(self.moves, [])
        commands.search.emit(SECOND)
        self.wait_until(lambda: bool(self.moves))
        self.assertEqual(self.moves, [(SECOND.request, "K*6a")])
        self.assertEqual(self.errors, [])
        self.assertEqual(len(self.pids), 1)

    def test_stop_timeout_discards_process(self):
        commands, thread = self.start_worker("no_stop", search_ms=None)
        self.wait_until(lambda: bool(self.pids))
        commands.search.emit(FIRST)
        self.wait_until(lambda: bool(self.info))
        commands.stop.emit()
        self.wait_until(thread.isFinished)
        self.assertEqual(self.moves, [])
        self.assertEqual(len(self.errors), 1)
        self.assertEqual(self.errors[0][0], FIRST.request)
        self.assertIn("STOPPING", self.errors[0][1])
        self.assertIn("[black] > quit", self.logs)

    def test_search_timeout_sends_stop_and_shuts_down(self):
        commands, thread = self.start_worker("no_search")
        self.wait_until(lambda: bool(self.pids))
        commands.search.emit(FIRST)
        self.wait_until(thread.isFinished)
        self.assertEqual(len(self.errors), 1)
        self.assertEqual(self.errors[0][0], FIRST.request)
        self.assertIn("SEARCHING", self.errors[0][1])
        self.assertLess(self.logs.index("[black] > stop"), self.logs.index("[black] > quit"))
        self.assertEqual(self.moves, [])

    def test_usi_timeout(self):
        self.check_initialization_timeout("no_usi", "WAIT_USI_OK")

    def test_ready_timeout(self):
        self.check_initialization_timeout("no_ready", "WAIT_READY_OK")

    def check_initialization_timeout(self, mode, state):
        _, thread = self.start_worker(mode, initialization_ms=350)
        self.wait_until(thread.isFinished)
        self.assertEqual(len(self.errors), 1)
        self.assertIn(state, self.errors[0][1])
        self.assertEqual(self.pids, [])

    def test_start_failure_notifies_once(self):
        _, thread = self.start_worker(engine_path=str(FIXTURE.with_suffix(".missing.exe")))
        self.wait_until(thread.isFinished)
        self.assertEqual(len(self.errors), 1)
        self.assertIn("FailedToStart", self.errors[0][1])

    def test_unexpected_exit_notifies_once(self):
        commands, thread = self.start_worker("crash")
        self.wait_until(lambda: bool(self.pids))
        commands.search.emit(FIRST)
        self.wait_until(thread.isFinished)
        self.assertEqual(len(self.errors), 1)
        self.assertEqual(self.errors[0][0], FIRST.request)

    def test_invalid_bestmove_notifies_once(self):
        commands, thread = self.start_worker("invalid")
        self.wait_until(lambda: bool(self.pids))
        commands.search.emit(FIRST)
        self.wait_until(thread.isFinished)
        self.assertEqual(len(self.errors), 1)
        self.assertIn("Invalid bestmove", self.errors[0][1])
        self.assertEqual(self.moves, [])

    def test_quit_timeout_kills_process_before_thread_exits(self):
        commands, thread = self.start_worker("ignore_quit")
        self.wait_until(lambda: bool(self.pids))
        commands.shutdown.emit()
        self.wait_until(thread.isFinished)
        self.assertIn("[black] quit timeout. kill process.", self.logs)
        self.assertEqual(self.errors, [])

    def test_ai_vs_ai_continues_through_thread_cleanup_and_window_closes(self):
        window = MainWindow()
        logs = []
        window.controller._debug_log_callback = logs.append
        window.show()
        # A slow quit forces a same-seat request to arrive before its old thread finishes.
        factory = partial(
            AIWorker,
            arguments=("-u", str(FIXTURE), "ignore_quit"),
            timeouts=EngineTimeouts(quit_ms=600),
        )
        with patch("source.controller.game_controller.AIWorker", factory):
            try:
                window.controller.new_game_from_settings({
                    "black_player": "AI",
                    "white_player": "AI",
                    "black_engine_path": PYTHON,
                    "white_engine_path": PYTHON,
                })
                self.wait_until(lambda: window.controller.black_player._pending_request is not None)
                self.wait_until(lambda: len(window.controller.position.get_move_history()) >= 4)
                self.assertEqual(
                    [move.to_usi() for move in window.controller.position.get_move_history()[:4]],
                    ["K*6f", "K*6a", "G*5f", "G*5a"],
                )
                self.assertGreaterEqual(logs.count("[black] > go depth 1"), 2)
                self.assertGreaterEqual(logs.count("[white] > go depth 1"), 2)
            finally:
                moves_at_close = window.controller.position.get_move_history()
                window.close()
                self.wait_until(lambda: not window.isVisible())
                self.assertFalse(window.controller.black_player.is_busy)
                self.assertFalse(window.controller.white_player.is_busy)
                self.assertEqual(window.controller.position.get_move_history(), moves_at_close)
