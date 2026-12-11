from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QProcess, QTimer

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

    def test_resignation_obeys_communication_deadline(self):
        for offset in (-1, 0, 1):
            with self.subTest(offset=offset):
                worker = self.new_worker()
                resigned = Mock()
                worker.resigned.connect(resigned)
                worker.search(SEARCH)
                self.monotonic_ns.return_value = 47_000 * NS_PER_MS + offset
                worker._on_stdout("bestmove resign")
                if offset < 0:
                    resigned.assert_called_once_with(SEARCH.request)
                    self.assertEqual(self.errors, [])
                else:
                    resigned.assert_not_called()
                    self.assertEqual(self.errors, [(SEARCH.request, "USI 応答期限切れ: SEARCHING")])
                self.assertEqual(self.moves, [])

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
                self.monotonic_ns.return_value += worker.timeouts.stop_ms * NS_PER_MS
                worker._on_timeout()
                self.assertEqual(worker.state, EngineState.QUITTING)
                self.assertEqual(self.commands(worker), [SEARCH.position_command, SEARCH.go_command, "stop", "quit"])
                self.assertTrue(any("gameover 未送信" in log for log in self.logs))
                self.assertEqual(len(self.errors), 1)
                self.monotonic_ns.return_value += worker.timeouts.quit_ms * NS_PER_MS
                worker._on_timeout()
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

    def observe_recovery_boundary(self, event, delta_ns, timer_first, *, already_received=False):
        worker = self.new_worker()
        worker.search(SEARCH)
        started_ns = SEARCH.response_timeout_ms * NS_PER_MS
        self.monotonic_ns.return_value = started_ns
        if already_received:
            worker._on_stdout("bestmove K*6f")
        else:
            worker._on_timeout()
            if event == "bestmove":
                worker.shutdown("lose")
            elif event == "GUI shutdown":
                self.monotonic_ns.return_value += 100 * NS_PER_MS
                worker._on_stdout("bestmove K*6f")

        self.monotonic_ns.return_value = started_ns + worker.timeouts.stop_ms * NS_PER_MS + delta_ns
        if timer_first:
            worker._on_timeout()
        if event == "bestmove":
            worker._on_stdout("bestmove K*6f")
        else:
            worker.shutdown("lose")
            if event == "GUI shutdown before bestmove":
                worker._on_stdout("bestmove K*6f")

        return {
            "commands": self.commands(worker)[2:],
            "errors": len(self.errors),
            "moves": self.moves.copy(),
            "state": worker.state.name,
            "gameover_skipped": any("gameover 未送信" in log for log in self.logs),
            "timer_starts": [call.args[0] for call in worker._deadline.start.call_args_list],
        }

    def recovery_boundary_cases(self):
        for event, already_received in (
            ("bestmove", False), ("GUI shutdown before bestmove", False),
            ("GUI shutdown", False), ("GUI shutdown", True),
        ):
            for delta_ns in (-1, 0, 1):
                for timer_first in ((False,) if delta_ns < 0 else (False, True)):
                    case = (event, already_received, delta_ns, timer_first)
                    yield case, self.observe_recovery_boundary(
                        event, delta_ns, timer_first, already_received=already_received,
                    )

    def test_recovery_boundary_cases_quit_once_without_applying_the_move(self):
        for case, result in self.recovery_boundary_cases():
            _, already_received, delta_ns, _ = case
            with self.subTest(case=case):
                self.assertEqual(result["state"], "QUITTING")
                self.assertEqual(result["errors"], 1)
                self.assertEqual(result["moves"], [])
                self.assertEqual(result["commands"].count("stop"), int(not already_received))
                self.assertEqual(result["commands"].count("quit"), 1)
                self.assertEqual(result["commands"][-1], "quit")
                if delta_ns < 0:
                    self.assertIn("gameover lose", result["commands"])
                # stop への応答を受け取っても、停止タイマーを掛け直さない。
                self.assertEqual(result["timer_starts"], [47_000, 1000, 1000])

    def test_recovery_deadline_takes_precedence_at_or_after_the_boundary(self):
        unexpected = []
        for case, result in self.recovery_boundary_cases():
            _, _, delta_ns, _ = case
            if delta_ns >= 0 and ("gameover lose" in result["commands"] or not result["gameover_skipped"]):
                unexpected.append((case, result["commands"], result["gameover_skipped"]))
        self.assertEqual(unexpected, [])

    def test_stop_deadline_starts_after_write_and_is_shared_with_gui_result_wait(self):
        worker = self.new_worker()
        stop_accepted_ns = 47_250 * NS_PER_MS

        def send(command):
            if command == "stop":
                self.monotonic_ns.return_value = stop_accepted_ns
            return True

        worker._process.send_line.side_effect = send
        worker.search(SEARCH)
        self.monotonic_ns.return_value = 47_000 * NS_PER_MS
        worker._on_timeout()
        self.assertEqual(worker._deadline_ns, stop_accepted_ns + 1000 * NS_PER_MS)
        worker._deadline.start.assert_called_with(1000)

        self.monotonic_ns.return_value = stop_accepted_ns + 500 * NS_PER_MS
        worker._on_timeout()
        self.assertEqual(worker.state, EngineState.STOPPING)
        worker._deadline.start.assert_called_with(500)
        worker._deadline.start.reset_mock()
        worker._on_stdout("bestmove K*6f")
        self.assertEqual(worker.state, EngineState.AWAITING_SHUTDOWN)
        self.assertEqual(worker._deadline_ns, stop_accepted_ns + 1000 * NS_PER_MS)
        worker._deadline.start.assert_not_called()

        self.monotonic_ns.return_value = worker._deadline_ns - 1
        worker._on_timeout()
        self.assertEqual(worker.state, EngineState.AWAITING_SHUTDOWN)
        worker._deadline.start.assert_called_once_with(1)
        worker.shutdown("lose")
        self.assertEqual(self.commands(worker)[2:], ["stop", "gameover lose", "quit"])

    def test_late_bestmove_deadline_starts_at_detection(self):
        worker = self.new_worker()
        worker.search(SEARCH)
        detected_ns = 47_125 * NS_PER_MS
        self.monotonic_ns.return_value = detected_ns

        def after_error(*_):
            self.monotonic_ns.return_value += 250 * NS_PER_MS

        worker.error.connect(after_error)
        worker._on_stdout("bestmove K*6f")
        self.assertEqual(worker.state, EngineState.AWAITING_SHUTDOWN)
        self.assertEqual(worker._deadline_ns, detected_ns + 1000 * NS_PER_MS)
        worker._deadline.start.assert_called_with(750)
        self.assertNotIn("stop", self.commands(worker))

    def test_old_timer_callback_does_not_shorten_the_quit_deadline(self):
        worker = self.new_worker()
        worker.search(SEARCH)
        self.monotonic_ns.return_value = 47_000 * NS_PER_MS
        worker._on_timeout()
        self.monotonic_ns.return_value += worker.timeouts.stop_ms * NS_PER_MS
        worker._on_timeout()
        self.assertEqual(worker.state, EngineState.QUITTING)
        quit_deadline_ns = self.monotonic_ns.return_value + 1000 * NS_PER_MS
        self.assertEqual(worker._deadline_ns, quit_deadline_ns)

        worker._on_timeout()
        self.monotonic_ns.return_value = quit_deadline_ns - 1
        worker._on_timeout()
        worker._deadline.start.assert_called_with(1)
        worker._process.kill.assert_not_called()
        self.monotonic_ns.return_value = quit_deadline_ns
        worker._on_timeout()
        worker._on_timeout()
        worker._process.kill.assert_called_once()
        self.assertEqual(self.commands(worker)[2:], ["stop", "quit"])
        self.assertEqual(len(self.errors), 1)

    def test_process_already_exited_is_finished_once_without_sending_quit(self):
        worker = self.new_worker()
        finished = Mock()
        worker.finished.connect(finished)
        worker._process.is_running = False
        worker.shutdown("lose")
        worker._on_process_finished(0, QProcess.ExitStatus.NormalExit)
        worker._on_timeout()
        self.assertEqual(self.commands(worker), [])
        self.assertEqual(worker.state, EngineState.FINISHED)
        self.assertIn("[black] gameover lose 未送信: エンジンが終了しました。", self.logs)
        finished.assert_called_once()

    def test_failed_writes_report_once_and_quit_or_kill_safely(self):
        for failing_command in ("stop", "gameover lose", "quit"):
            with self.subTest(failing_command=failing_command):
                worker = self.new_worker()
                finished = Mock()
                worker.finished.connect(finished)
                worker._process.send_line.side_effect = lambda command: command != failing_command
                if failing_command == "stop":
                    worker.search(SEARCH)
                worker.shutdown("lose")
                worker.shutdown("win")
                self.assertEqual(worker.state, EngineState.QUITTING)
                self.assertEqual(self.commands(worker).count(failing_command), 1)
                self.assertEqual(self.commands(worker).count("quit"), 1)
                self.assertEqual(len(self.errors), 1)
                self.assertEqual(worker._process.kill.call_count, int(failing_command == "quit"))
                worker._on_process_finished(0, QProcess.ExitStatus.NormalExit)
                worker._on_process_finished(0, QProcess.ExitStatus.NormalExit)
                self.assertEqual(worker.state, EngineState.FINISHED)
                finished.assert_called_once()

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
