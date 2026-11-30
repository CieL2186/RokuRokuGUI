from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QTimer

from source.controller.match_controller import SearchRequest
from source.engine.ai_worker import AIWorker, EngineSearch, EngineState, EngineTimeouts
from source.engine.usi_process import USIProcess


NS_PER_MS = 1_000_000
SEARCH = EngineSearch(
    SearchRequest(1, 1, "black"), "position startpos", "go btime 45000 wtime 0 byoyomi 0", 47_000,
)


class SearchDeadlineTest(unittest.TestCase):
    def setUp(self):
        self.monotonic_ns = Mock(return_value=0)
        clock = patch("source.engine.ai_worker.monotonic_ns", self.monotonic_ns)
        clock.start()
        self.addCleanup(clock.stop)

    def new_worker(self):
        self.monotonic_ns.return_value = 0
        worker = AIWorker("black", "fixture", timeouts=EngineTimeouts(search_ms=30_000))
        worker.state = EngineState.READY
        worker._deadline = Mock(spec=QTimer)
        worker._process = Mock(spec=USIProcess, is_running=True)
        worker._process.send_line.return_value = True
        self.errors = []
        self.moves = []
        self.rejected = []
        self.logs = []
        worker.error.connect(lambda request, reason: self.errors.append((request, reason)))
        worker.move_ready.connect(lambda request, move: self.moves.append((request, move.to_usi())))
        worker.search_rejected.connect(lambda request, _: self.rejected.append(request))
        worker.debug_log.connect(self.logs.append)
        return worker

    def commands(self, worker):
        return [call.args[0] for call in worker._process.send_line.call_args_list]

    def test_request_timeout_is_measured_from_go_and_accepts_a_response_after_30_seconds(self):
        worker = self.new_worker()

        def send(command):
            if command == SEARCH.go_command:
                self.monotonic_ns.return_value = 500 * NS_PER_MS
            return True

        worker._process.send_line.side_effect = send
        worker.search(SEARCH)
        self.assertEqual(self.commands(worker), [SEARCH.position_command, SEARCH.go_command])
        worker._deadline.start.assert_called_once_with(47_000)
        self.monotonic_ns.return_value = 30_500 * NS_PER_MS
        worker._on_timeout()
        worker._deadline.start.assert_called_with(17_000)
        self.monotonic_ns.return_value = 47_500 * NS_PER_MS - 1
        worker._on_stdout("bestmove K*6f")
        self.assertEqual(self.moves, [(SEARCH.request, "K*6f")])
        self.assertEqual(self.errors, [])
        self.assertEqual(worker.state, EngineState.READY)

    def test_bestmove_at_or_after_the_deadline_is_only_drained(self):
        for delta_ns in (0, 1):
            with self.subTest(delta_ns=delta_ns):
                worker = self.new_worker()
                worker.search(SEARCH)
                self.monotonic_ns.return_value = 47_000 * NS_PER_MS + delta_ns
                worker._on_stdout("bestmove K*6f")
                self.assertEqual(self.moves, [])
                self.assertEqual(self.errors, [(SEARCH.request, "USI 応答期限切れ: SEARCHING")])
                self.assertEqual(worker.state, EngineState.AWAITING_SHUTDOWN)
                worker._deadline.start.assert_called_with(worker.timeouts.stop_ms)

                other = replace(SEARCH, request=SearchRequest(1, 2, "black"))
                worker.search(other)
                self.assertEqual(self.rejected, [other.request])
                worker.shutdown("lose")
                worker.shutdown("win")
                self.assertEqual(self.commands(worker),
                                 [SEARCH.position_command, SEARCH.go_command, "gameover lose", "quit"])

    def test_timeout_drains_stop_and_uses_the_gui_outcome_in_either_order(self):
        for shutdown_first in (True, False):
            with self.subTest(shutdown_first=shutdown_first):
                worker = self.new_worker()
                worker.search(SEARCH)
                self.monotonic_ns.return_value = 47_000 * NS_PER_MS
                worker._on_timeout()
                self.assertEqual(worker.state, EngineState.STOPPING)
                worker._deadline.start.assert_called_with(worker.timeouts.stop_ms)
                if shutdown_first:
                    worker.shutdown("lose")
                worker._on_stdout("bestmove K*6f")
                if not shutdown_first:
                    self.assertEqual(worker.state, EngineState.AWAITING_SHUTDOWN)
                    worker._deadline.start.assert_called_with(worker.timeouts.stop_ms)
                    worker.shutdown("lose")
                self.assertEqual(worker.state, EngineState.QUITTING)
                self.assertEqual(self.moves, [])
                self.assertEqual(len(self.errors), 1)
                self.assertEqual(self.commands(worker),
                                 [SEARCH.position_command, SEARCH.go_command, "stop", "gameover lose", "quit"])

    def test_recovery_without_a_result_or_a_stop_reply_has_a_finite_exit(self):
        for bestmove_received in (True, False):
            with self.subTest(bestmove_received=bestmove_received):
                worker = self.new_worker()
                worker.search(SEARCH)
                self.monotonic_ns.return_value = 47_000 * NS_PER_MS
                worker._on_timeout()
                if bestmove_received:
                    worker._on_stdout("bestmove K*6f")
                worker._on_timeout()
                self.assertEqual(worker.state, EngineState.QUITTING)
                self.assertEqual(self.commands(worker), [SEARCH.position_command, SEARCH.go_command, "stop", "quit"])
                self.assertTrue(any("gameover 未送信" in log for log in self.logs))
                self.assertEqual(len(self.errors), 1)
                worker._on_timeout()
                worker._process.kill.assert_called_once()

    def test_process_error_while_draining_logs_why_gameover_was_skipped(self):
        worker = self.new_worker()
        worker.search(SEARCH)
        self.monotonic_ns.return_value = 47_000 * NS_PER_MS
        worker._on_timeout()
        worker._on_process_error("Crashed")
        self.assertEqual(self.commands(worker), [SEARCH.position_command, SEARCH.go_command, "stop", "quit"])
        self.assertIn("[black] gameover 未送信: Crashed", self.logs)
        self.assertEqual(len(self.errors), 1)

    def test_qt_timer_limit_is_split_using_the_same_absolute_deadline(self):
        worker = self.new_worker()
        max_qt_ms = 2_147_483_647
        worker.search(replace(SEARCH, response_timeout_ms=max_qt_ms + 1500))
        worker._deadline.start.assert_called_with(max_qt_ms)
        self.monotonic_ns.return_value = max_qt_ms * NS_PER_MS
        worker._on_timeout()
        worker._deadline.start.assert_called_with(1500)
        self.assertEqual(self.errors, [])
        self.monotonic_ns.return_value += 1500 * NS_PER_MS
        worker._on_timeout()
        self.assertEqual(worker.state, EngineState.STOPPING)
        self.assertEqual(len(self.errors), 1)
