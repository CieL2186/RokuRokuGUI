from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QProcess, QSettings, QTimer
from PySide6.QtWidgets import QApplication

from source.controller.game_controller import AIPlayer, GameController
from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason, GameState, MatchController, SearchRequest, SearchStop
from source.engine.ai_worker import AIWorker, EngineSearch, EngineState
from source.engine.search_limits import SearchMode, SearchSettings
from source.engine.usi_process import USIProcess
from source.gui.main_window import MainWindow
from test_engine_communication import FIXTURE, PYTHON
from test_match_search import FIRST_MOVE, Player


class WorkerPauseTest(unittest.TestCase):
    def setUp(self):
        self.worker = AIWorker("black", "fixture")
        self.worker.state = EngineState.READY
        self.worker._deadline = Mock(spec=QTimer)
        self.worker._process = Mock(spec=USIProcess, is_running=True)
        self.worker._process.send_line.return_value = True
        self.search = EngineSearch(SearchRequest(1, 1, "black"), "position startpos", cancellation=Event())
        self.stop = SearchStop(self.search.request, 1)
        self.acks, self.moves, self.errors = Mock(), Mock(), Mock()
        self.worker.pause_completed.connect(self.acks)
        self.worker.move_ready.connect(self.moves)
        self.worker.error.connect(self.errors)
        self.now = Mock(return_value=0)
        clock = patch("source.engine.ai_worker.monotonic_ns", self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def commands(self):
        return [call.args[0] for call in self.worker._process.send_line.call_args_list]

    def cancel(self):
        self.search.cancellation.set()
        self.worker.pause_search(self.stop)

    def test_cancelled_before_worker_handles_the_search(self):
        self.search.cancellation.set()
        self.worker.search(self.search)
        self.worker.pause_search(self.stop)
        self.worker.pause_search(self.stop)
        self.assertEqual(self.commands(), [])
        self.acks.assert_called_once_with(self.stop)
        self.errors.assert_not_called()

    def test_bestmove_before_cancel_slot_can_satisfy_stop_from_ready(self):
        for cancelled_before_reply in (False, True):
            with self.subTest(cancelled_before_reply=cancelled_before_reply):
                search = replace(self.search, request=SearchRequest(1, int(cancelled_before_reply) + 1, "black"),
                                 cancellation=Event())
                stop = SearchStop(search.request, search.request.search_id)
                self.acks.reset_mock()
                self.moves.reset_mock()
                self.worker.search(search)
                if cancelled_before_reply:
                    search.cancellation.set()
                self.worker._on_stdout("bestmove K*6f")
                self.assertIs(self.worker.state, EngineState.READY)
                self.worker.pause_search(stop)
                self.acks.assert_called_once_with(stop)
                if cancelled_before_reply:
                    self.moves.assert_not_called()
                else:
                    self.moves.assert_called_once_with(search.request, FIRST_MOVE)
        self.assertNotIn("stop", self.commands())
        self.errors.assert_not_called()

    def test_stop_matches_the_request_and_discards_a_duplicate_reply(self):
        self.worker.search(self.search)
        self.worker.pause_search(replace(self.stop, request=SearchRequest(2, 1, "black")))
        self.assertIs(self.worker.state, EngineState.SEARCHING)
        self.cancel()
        self.worker.pause_search(self.stop)
        self.worker._on_stdout("readyok")
        self.assertIs(self.worker.state, EngineState.STOPPING)
        self.acks.assert_not_called()
        self.worker._on_stdout("bestmove resign")
        self.worker._on_stdout("bestmove K*6f")
        self.worker.pause_search(self.stop)
        self.assertEqual(self.commands(), ["position startpos", "go depth 1", "stop"])
        self.acks.assert_called_once_with(self.stop)
        self.moves.assert_not_called()
        self.errors.assert_not_called()

    def test_stop_reply_at_deadline_fails_and_never_acknowledges_ready(self):
        self.worker.search(self.search)
        self.cancel()
        self.now.return_value = self.worker.timeouts.stop_ms * 1_000_000
        self.worker._on_stdout("bestmove K*6f")
        self.worker._on_stdout("bestmove K*6f")
        self.assertIs(self.worker.state, EngineState.QUITTING)
        self.assertEqual(self.commands()[-2:], ["stop", "quit"])
        self.errors.assert_called_once_with(self.search.request, "USI 応答期限切れ: STOPPING")
        self.acks.assert_not_called()
        self.moves.assert_not_called()

    def test_stop_write_failure_reports_the_current_search_and_quits(self):
        self.worker._process.send_line.side_effect = lambda command: command != "stop"
        self.worker.search(self.search)
        self.cancel()
        self.assertIs(self.worker.state, EngineState.QUITTING)
        self.assertEqual(self.commands()[-2:], ["stop", "quit"])
        self.errors.assert_called_once()
        self.assertEqual(self.errors.call_args.args[0], self.search.request)
        self.acks.assert_not_called()

    def test_reply_flushed_at_process_exit_cannot_acknowledge_a_reusable_worker(self):
        self.worker.search(self.search)
        self.cancel()
        self.worker._process.is_running = False
        self.worker._on_stdout("bestmove K*6f")
        self.worker._on_process_finished(7, QProcess.ExitStatus.CrashExit)
        self.assertIs(self.worker.state, EngineState.FINISHED)
        self.acks.assert_not_called()
        self.moves.assert_not_called()
        self.errors.assert_called_once()

    def test_queued_old_search_timeout_uses_the_current_stop_deadline(self):
        search = replace(self.search, response_timeout_ms=10)
        self.worker.search(search)
        search.cancellation.set()
        self.now.return_value = 10_000_000
        self.worker._on_timeout()
        self.assertIs(self.worker.state, EngineState.STOPPING)
        self.worker.pause_search(self.stop)
        self.worker._on_timeout()
        self.errors.assert_not_called()
        self.worker._on_stdout("bestmove K*6f")
        self.acks.assert_called_once_with(self.stop)
        self.assertEqual(self.commands().count("stop"), 1)


class ResumeSearchLimitsTest(unittest.TestCase):
    def observe(self, mode, settings, elapsed, *, main=60_000, lose=True):
        self.now = 0.0
        match = MatchController(now=lambda: self.now)
        clock = MatchClock({"time_mode": mode, "lose_on_time": lose, "byoyomi_ms": 35_000,
                            "black_increment_ms": 500, "white_increment_ms": 750}, now=lambda: self.now)
        clock.remaining_ms.update(black=main, white=120_000)
        before = clock.snapshot_remaining()
        player = AIPlayer("black", "fixture", search_settings=settings)
        searches = []
        player._search_requested.connect(searches.append)
        match.setup_players(player, Player(True))
        match.set_match_clock(clock)
        match.new_game()
        self.now = elapsed / 1000
        self.assertTrue(match.pause())
        self.assertTrue(match.complete_pause(match.stopping_search))
        self.now += 30
        self.assertTrue(match.resume())
        self.assertEqual(clock.snapshot_remaining(), before)
        self.assertEqual(clock.increment_ms["black"], 500)
        self.assertEqual(clock.elapsed_ms(), elapsed)
        self.assertEqual(searches[0].position_command, searches[1].position_command)
        return searches

    def test_clock_limits_and_response_timeout_follow_remaining_turn_budget(self):
        clock = SearchSettings(SearchMode.CLOCK)
        cases = (
            ("main_time", 60_000, 12_000, True, "go btime 48000 wtime 120000 byoyomi 0", 50_000),
            ("byoyomi", 0, 12_000, True, "go btime 0 wtime 0 byoyomi 23000", 30_000),
            ("increment", 1000, 1200, True, "go btime 0 wtime 120000 binc 300 winc 750", 30_000),
            ("increment", 1000, 600, True, "go btime 400 wtime 120000 binc 500 winc 750", 30_000),
            ("main_time", 1000, 1000, True, "go btime 0 wtime 120000 byoyomi 0", 30_000),
            ("main_time", 1000, 1200, False, "go movetime 300", 30_000),
        )
        for mode, main, elapsed, lose, command, timeout in cases:
            with self.subTest(mode=mode, command=command):
                _, resumed = self.observe(mode, clock, elapsed, main=main, lose=lose)
                self.assertEqual((resumed.go_command, resumed.response_timeout_ms), (command, timeout))

    def test_fixed_limits_are_applied_in_full_to_each_go(self):
        for mode, limit in ((SearchMode.DEPTH, 4), (SearchMode.NODES, 372_000), (SearchMode.MOVETIME, 70_000)):
            with self.subTest(mode=mode):
                first, resumed = self.observe("none", SearchSettings(mode, limit), 1500)
                self.assertEqual(first.go_command, f"go {mode.value} {limit}")
                self.assertEqual(resumed.go_command, first.go_command)
                self.assertEqual(resumed.response_timeout_ms, first.response_timeout_ms)


class EnginePauseIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_until(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.002)
        self.app.processEvents()
        self.assertTrue(predicate(), "Expected Qt event did not arrive")

    def cleanup_match(self, controller):
        controller.drain_ai_turns()
        self.wait_until(lambda: not controller._engines)

    def start(self, mode, release=None, *, white_ai=False):
        logs = []
        controller = GameController(object(), debug_log_callback=logs.append)
        arguments = ("-u", str(FIXTURE), mode)
        if release is not None:
            arguments += (str(release),)
        factory = partial(AIWorker, arguments=arguments)
        with patch("source.controller.game_controller.AIWorker", factory):
            controller.new_game_from_settings({"black_player": "AI", "black_engine_path": PYTHON,
                                               "white_player": "AI" if white_ai else "Human",
                                               "white_engine_path": PYTHON})
        self.addCleanup(self.cleanup_match, controller)
        return controller, logs

    def test_pause_after_go_drains_reply_reuses_pid_and_restarts_once(self):
        controller, logs = self.start("hold", white_ai=True)
        match = controller.match_controller
        player = controller.black_player
        thread = player._thread
        self.wait_until(lambda: any(line.startswith("[black] < info string searching") for line in logs))
        self.assertTrue(controller.pause_match())
        self.assertFalse(controller.resume_match())
        self.wait_until(controller.can_resume_match)
        self.assertEqual(logs.count("[black] > go depth 1"), 1)
        self.assertEqual(logs.count("[black] > stop"), 1)
        self.assertEqual(match.position.move_history, [])
        self.assertFalse(controller.rematch_pending)
        self.assertTrue(controller.resume_match())
        self.assertFalse(controller.resume_match())
        self.wait_until(lambda: match.position.move_history == [FIRST_MOVE])
        searching = [line for line in logs if line.startswith("[black] < info string searching")]
        self.assertEqual(len(searching), 2)
        self.assertEqual(len({line.rsplit("pid=", 1)[1] for line in searching}), 1)
        self.assertIs(player._thread, thread)
        self.assertEqual(logs.count("[black] > isready"), 1)
        self.assertEqual(logs.count("[black] > usinewgame"), 1)
        self.assertEqual(logs.count("[black] > quit"), 0)

    def test_pause_between_position_and_go_suppresses_the_outstanding_go(self):
        entered, release = Event(), Event()
        send = AIWorker._send

        def gated_send(worker, command, **kwargs):
            sent = send(worker, command, **kwargs)
            if command.startswith("position ") and not entered.is_set():
                entered.set()
                release.wait(4)
            return sent

        with patch.object(AIWorker, "_send", gated_send):
            controller, logs = self.start("normal")
            try:
                self.wait_until(entered.is_set)
                self.assertTrue(controller.pause_match())
            finally:
                release.set()
            self.wait_until(controller.can_resume_match)
            self.assertFalse(any(" > go " in line or line.endswith(" > stop") for line in logs))
            self.assertTrue(controller.resume_match())
            self.wait_until(lambda: controller.position.move_history == [FIRST_MOVE])
            self.assertEqual(logs.count("[black] > go depth 1"), 1)

    def test_pause_racing_the_final_go_write_recovers_that_search_before_restart(self):
        entered, release = Event(), Event()
        send = AIWorker._send

        def gated_go(worker, command, **kwargs):
            if command.startswith("go ") and not entered.is_set():
                entered.set()
                release.wait(4)
            return send(worker, command, **kwargs)

        with patch.object(AIWorker, "_send", gated_go):
            controller, logs = self.start("hold")
            try:
                self.wait_until(entered.is_set)
                self.assertTrue(controller.pause_match())
                self.assertFalse(controller.resume_match())
            finally:
                release.set()
            self.wait_until(controller.can_resume_match)
            self.assertEqual(logs.count("[black] > go depth 1"), 1)
            self.assertEqual(logs.count("[black] > stop"), 1)
            self.assertFalse(controller.position.move_history)
            self.assertTrue(controller.resume_match())
            self.wait_until(lambda: controller.position.move_history == [FIRST_MOVE])
            self.assertEqual(logs.count("[black] > go depth 1"), 2)

    def test_stop_failure_or_process_exit_ends_and_reaps_the_current_engine(self):
        for mode in ("no_stop", "exit_on_stop", "stop_reply_then_exit"):
            with self.subTest(mode=mode):
                controller, logs = self.start(mode)
                player = controller.black_player
                self.wait_until(lambda: "[black] > go depth 1" in logs)
                self.assertTrue(controller.pause_match())
                self.wait_until(lambda: controller.is_ended() and not player.is_busy)
                self.assertIs(controller.match_controller.result.reason, EndReason.ENGINE_ERROR)
                self.assertFalse(controller.can_resume_match())
                self.assertFalse(controller.position.move_history)
                self.assertEqual(logs.count("[black] > stop"), 1)

    def test_window_settings_cancel_keeps_pause_and_window_close_reaps_resident_engine(self):
        with TemporaryDirectory() as folder:
            settings = QSettings(str(Path(folder) / "settings.ini"), QSettings.Format.IniFormat)
            window = MainWindow(kifu_settings=settings)
            controller = window.controller
            logs = []
            controller._debug_log_callback = logs.append
            factory = partial(AIWorker, arguments=("-u", str(FIXTURE), "hold"))
            with patch("source.controller.game_controller.AIWorker", factory):
                controller.new_game_from_settings({"black_player": "AI", "black_engine_path": PYTHON})
            window.show()
            player = controller.black_player
            try:
                self.wait_until(lambda: "[black] > go depth 1" in logs)
                self.assertTrue(controller.pause_match())
                self.wait_until(controller.can_resume_match)
                with patch.object(window.match_setting_dialog, "exec", return_value=0):
                    window._on_match_clicked()
                self.assertTrue(controller.can_resume_match())
                self.assertIsNotNone(window.file_actions.open_unavailable())
                self.assertIsNone(controller.game_result)
            finally:
                window.close()
                self.wait_until(lambda: not window.isVisible() and not player.is_busy)
            self.assertEqual(logs.count("[black] > stop"), 1)
            self.assertEqual(logs.count("[black] > quit"), 1)

    def test_end_operations_win_while_draining_and_ignore_old_engine_notifications(self):
        for operation in ("interrupt", "new", "close"):
            with self.subTest(operation=operation), TemporaryDirectory() as folder:
                release = Path(folder) / "release"
                controller, logs = self.start("gated_stop", release)
                match = controller.match_controller
                old_match_id = match.match_id
                player = controller.black_player
                try:
                    self.wait_until(lambda: "[black] > go depth 1" in logs)
                    self.assertTrue(controller.pause_match())
                    stop = match.stopping_search
                    self.wait_until(lambda: "[black] > stop" in logs)
                    self.assertIs(match.state, GameState.PAUSING)
                    if operation == "interrupt":
                        controller.interrupt_match()
                    elif operation == "new":
                        controller.new_game_from_settings({})
                        self.assertEqual(match.match_id, old_match_id)
                    else:
                        self.assertTrue(controller.drain_ai_turns())
                    self.assertIs(match.result.reason, EndReason.INTERRUPTED)
                    self.assertIsNone(match.stopping_search)
                finally:
                    release.touch()
                self.wait_until(lambda: not player.is_busy)
                if operation == "new":
                    self.wait_until(lambda: match.match_id != old_match_id)
                    self.assertIs(match.state, GameState.WAIT_HUMAN)
                else:
                    self.assertIs(match.state, GameState.ENDED)
                controller._on_engine_pause_completed(player, stop)
                controller._on_engine_failure(player, stop.request, "旧エンジン")
                self.assertFalse(controller.resume_match())
                self.assertFalse(match.position.move_history)
                self.assertEqual(logs.count("[black] > stop"), 1)
                self.assertEqual(logs.count("[black] > quit"), 1)
