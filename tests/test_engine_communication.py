from copy import deepcopy
from functools import partial
import os
from pathlib import Path
import sys
import time
import unittest
import weakref
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication

from source.controller.game_controller import AIPlayer, GameController
from source.controller.end_settings import Adjudication
from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason, GameState, MatchController, MatchOutcome, SearchRequest
from source.core.move import Move
from source.core.position import Position
from source.engine.match_transport import MatchTransport
from source.engine.ai_worker import AIWorker, EngineSearch, EngineState, EngineTimeouts
from source.engine.search_limits import SearchMode, SearchSettings
from source.engine.usi_transport import _lines
from transport_fixture import with_mailbox
from source.gui.main_window import MainWindow
from source.engine.usi_transport import Kind, State
from qt_test_support import destroy_main_window, wait_for_transport_event, run_events_for, show_before_engine_start, wait_for_qt
from test_impasse import contested_position


FIXTURE = Path(__file__).parent / "fixtures" / "usi_engine.py"
PYTHON = sys._base_executable
FIRST = with_mailbox(EngineSearch(SearchRequest(1, 1, "black"), "position startpos"))
SECOND = with_mailbox(EngineSearch(SearchRequest(1, 2, "black"), "position startpos moves K*6f"))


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
        self.assertTrue(wait_for_qt(predicate, seconds=5), "Expected Qt event did not arrive")
        # Deliver pending notifications and check the settled state as before.
        run_events_for(1)
        self.assertTrue(predicate(), "Expected Qt event did not arrive")

    def test_destroyed_players_do_not_accumulate_controller_callbacks(self):
        controller = GameController(object())
        before = weakref.getweakrefcount(controller)
        for _ in range(20):
            player = AIPlayer("black", "engine")
            controller._connect_player(player)
            player.deleteLater()
            QCoreApplication.sendPostedEvents(player, QEvent.Type.DeferredDelete)
        self.assertEqual(weakref.getweakrefcount(controller), before)

    def test_player_keeps_references_until_worker_thread_joins(self):
        player = AIPlayer("black", "engine")
        entered, release = Event(), Event()
        run = MatchTransport._run

        def delayed_finish(transport):
            run(transport)
            entered.set()
            release.wait(4)

        with patch.object(MatchTransport, "_run", delayed_finish):
            player._worker = AIWorker("black", "engine")
            worker = player._worker
            worker.finished.connect(player._engine_finished)
            idle = Mock()
            player.idle.connect(idle)
            worker.start_match(1)
            try:
                self.assertTrue(entered.wait(2))
                worker._poll_transport()
                self.assertIs(player._worker, worker)
                self.assertTrue(player.is_busy)
                idle.assert_not_called()
            finally:
                release.set()
            self.wait_until(lambda: not player.is_busy)
            self.assertIsNone(player._worker)
            self.assertTrue(worker._transport.reaped)
            idle.assert_called_once_with(player)

    def test_stale_reaper_cannot_clear_next_search(self):
        player = AIPlayer("black", "engine")
        old_worker = AIWorker("black", "engine")
        old_worker.finished.connect(player._engine_finished)
        new_worker = AIWorker("black", "engine")
        player._worker = new_worker
        idle = Mock()
        player.idle.connect(idle)
        old_worker.finished.emit()
        self.assertIs(player._worker, new_worker)
        self.assertTrue(player.is_busy)
        idle.assert_not_called()

    def start_worker(self, mode="normal", *, engine_path=PYTHON, **timeout_options):
        defaults = {"initialization_ms": 800, "search_ms": 300, "stop_ms": 150, "quit_ms": 150}
        worker = AIWorker(
            "black",
            engine_path,
            arguments=("-u", str(FIXTURE), mode),
            timeouts=EngineTimeouts(**(defaults | timeout_options)),
        )
        commands = WorkerCommands()
        self.pids = []
        self.moves = []
        self.errors = []
        self.stopped = []
        self.rejected = []
        self.info = []
        self.logs = []
        self.completion = []
        wire = MatchTransport._wire

        def observe(transport, direction, line, stamp):
            if direction == "<" and line.startswith("info ") and transport._active is not None:
                key = transport._active.key
                self.info.append((SearchRequest(key.request_id, key.search_id, "black"), line[5:]))
            wire(transport, direction, line, stamp)

        hook = patch.object(MatchTransport, "_wire", observe)
        hook.start()
        self.addCleanup(hook.stop)
        commands.search.connect(worker.search)
        commands.stop.connect(worker.stop_search)
        commands.shutdown.connect(worker.shutdown)
        worker.ready.connect(self.pids.append)
        worker.move_ready.connect(lambda request, move: self.moves.append((request, move.to_usi())))
        worker.error.connect(lambda request, error: self.errors.append((request, error)))
        worker.search_stopped.connect(self.stopped.append)
        worker.search_rejected.connect(lambda request, error: self.rejected.append(request))
        worker.debug_log.connect(self.logs.append)
        worker.finished.connect(
            lambda: self.completion.append((worker.state, not worker._transport.reaped))
        )
        self.addCleanup(self.stop_worker, commands, worker)
        worker.start_match(1)
        return commands, worker

    def stop_worker(self, commands, worker):
        if worker.state is not EngineState.FINISHED:
            commands.shutdown.emit()
        self.wait_until(lambda: worker.state is EngineState.FINISHED)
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
        data = "info string 評価\r\nreadyok\npart".encode("utf-8")
        split = len(b"info string ") + 1
        stream = Mock()
        stream.read.side_effect = [data[:split], data[split:], b"ial\n", b""]
        lines = _lines(stream, 256 * 1024)
        self.assertEqual(next(lines).decode(), "info string 評価")
        self.assertEqual(next(lines).decode(), "readyok")
        self.assertEqual(stream.read.call_count, 2)
        self.assertEqual(next(lines).decode(), "partial")
        self.assertEqual(list(lines), [])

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
        self.wait_until(lambda: thread.state is EngineState.FINISHED)
        self.assertEqual(self.moves, [])
        self.assertEqual(len(self.errors), 1)
        self.assertEqual(self.errors[0][0], FIRST.request)
        self.assertIn("STOPPING", self.errors[0][1])
        self.assertIn("[black] > quit", self.logs)

    def test_search_timeout_sends_stop_and_shuts_down(self):
        commands, thread = self.start_worker("no_search")
        self.wait_until(lambda: bool(self.pids))
        commands.search.emit(FIRST)
        self.wait_until(lambda: thread.state is EngineState.FINISHED)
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
        self.wait_until(lambda: thread.state is EngineState.FINISHED)
        self.assertEqual(len(self.errors), 1)
        self.assertIn(state, self.errors[0][1])
        self.assertEqual(self.pids, [])

    def test_start_failure_notifies_once(self):
        _, thread = self.start_worker(engine_path=str(FIXTURE.with_suffix(".missing.exe")))
        self.wait_until(lambda: thread.state is EngineState.FINISHED)
        self.assertEqual(len(self.errors), 1)
        self.assertIn("FailedToStart", self.errors[0][1])

    def test_unexpected_exit_notifies_once(self):
        commands, thread = self.start_worker("crash")
        self.wait_until(lambda: bool(self.pids))
        commands.search.emit(FIRST)
        self.wait_until(lambda: thread.state is EngineState.FINISHED)
        self.assertEqual(len(self.errors), 1)
        self.assertEqual(self.errors[0][0], FIRST.request)

    def test_invalid_bestmove_notifies_once(self):
        commands, thread = self.start_worker("invalid")
        self.wait_until(lambda: bool(self.pids))
        commands.search.emit(FIRST)
        self.wait_until(lambda: thread.state is EngineState.FINISHED)
        self.assertEqual(len(self.errors), 1)
        self.assertIn("Invalid bestmove", self.errors[0][1])
        self.assertEqual(self.moves, [])

    def test_quit_timeout_kills_process_before_thread_exits(self):
        commands, thread = self.start_worker("ignore_quit")
        self.wait_until(lambda: bool(self.pids))
        commands.shutdown.emit()
        self.wait_until(lambda: thread.state is EngineState.FINISHED)
        self.assertIn("[black] quit timeout. kill process.", self.logs)
        self.assertEqual(self.errors, [])

    def test_ai_vs_ai_reuses_both_engines_and_window_closes(self):
        window = MainWindow()
        self.addCleanup(destroy_main_window, window)
        logs = []
        window.controller._debug_log_callback = logs.append
        show_before_engine_start(window)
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
                black = window.controller.black_player
                white = window.controller.white_player
                threads = (black._worker._transport, white._worker._transport)
                self.wait_until(lambda: len(window.controller.position.get_move_history()) >= 4)
                self.assertEqual(
                    [move.to_usi() for move in window.controller.position.get_move_history()[:4]],
                    ["K*6f", "K*6a", "G*5f", "G*5a"],
                )
                self.assertGreaterEqual(logs.count("[black] > go depth 1"), 2)
                self.assertGreaterEqual(logs.count("[white] > go depth 1"), 2)
                self.assertEqual((black._worker._transport, white._worker._transport), threads)
                self.assertIsNot(threads[0], threads[1])
                pids = {
                    side: {line.rsplit("pid=", 1)[-1] for line in logs
                           if line.startswith(f"[{side}] < info string searching")}
                    for side in ("black", "white")
                }
                self.assertEqual(len(pids["black"]), 1)
                self.assertEqual(len(pids["white"]), 1)
                self.assertNotEqual(pids["black"], pids["white"])
                for side in pids:
                    self.assertEqual(logs.count(f"[{side}] > usinewgame"), 1)
            finally:
                moves_at_close = window.controller.position.get_move_history()
                window.close()
                self.wait_until(lambda: not window.isVisible())
                self.assertFalse(window.controller.black_player.is_busy)
                self.assertFalse(window.controller.white_player.is_busy)
                self.assertEqual(window.controller.position.get_move_history(), moves_at_close)

    def start_gui_match(self, black, white, *, release=None, initialization_ms=5000, stop_ms=1000,
                        position=None, **settings):
        window = MainWindow()
        self.addCleanup(destroy_main_window, window)
        show_before_engine_start(window)
        controller = window.controller
        logs = []
        controller._debug_log_callback = logs.append
        self.addCleanup(self.wait_until, lambda: not window.isVisible())
        self.addCleanup(window.close)

        def worker_factory(side, **kwargs):
            mode = black if side == "black" else white
            arguments = ("-u", str(FIXTURE), mode)
            if release is not None:
                arguments += (str(release),)
            return AIWorker(side, **kwargs, arguments=arguments,
                            timeouts=EngineTimeouts(initialization_ms=initialization_ms, stop_ms=stop_ms, quit_ms=250))

        factory = patch("source.controller.game_controller.AIWorker", worker_factory)
        factory.start()
        self.addCleanup(factory.stop)
        match_settings = {
            "black_player": "AI" if black else "Human",
            "white_player": "AI" if white else "Human",
            "black_engine_path": PYTHON,
            "white_engine_path": PYTHON,
            **settings,
        }
        if position is None:
            controller.new_game_from_settings(match_settings)
        else:
            controller._request_new_game(match_settings, position)
        return window, controller, logs

    def release_file(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name) / "ready"

    def test_waits_for_both_engines_before_clock_and_first_search(self):
        release = self.release_file()
        window, controller, logs = self.start_gui_match("normal", "gated_ready", release=release)
        self.addCleanup(release.touch)
        self.wait_until(lambda: "[black] > usinewgame" in logs and len(controller._awaiting_ready) == 1)
        self.assertEqual(controller.match_controller.state, GameState.PREPARING)
        self.assertIsNone(controller.match_clock.turn_started_at)
        self.assertIn("準備中", window.status_label.text())
        self.assertFalse(any("> go" in line for line in logs))
        release.touch()
        self.wait_until(lambda: len(controller.position.get_move_history()) >= 2)
        self.assertNotIn("準備中", window.status_label.text())

    def test_preparing_blocks_human_input_and_undo(self):
        release = self.release_file()
        _, controller, logs = self.start_gui_match(None, "gated_ready", release=release)
        self.addCleanup(release.touch)
        self.wait_until(lambda: "[white] > isready" in logs)
        controller.select_hand_piece("black", "K")
        controller.handle_square_clicked("6f")
        controller.undo_move()
        self.assertIsNone(controller.black_player._selected_hand_piece)
        self.assertEqual(controller.position.get_move_history(), [])
        self.assertIsNone(controller.match_clock.turn_started_at)
        release.touch()
        self.wait_until(lambda: controller.match_controller.state == GameState.WAIT_HUMAN)
        self.assertEqual(controller.match_clock.current_side, "black")

    def test_new_game_while_preparing_only_runs_latest_request_after_reap(self):
        release = self.release_file()
        window, controller, logs = self.start_gui_match("gated_ready", None, release=release)
        self.addCleanup(release.touch)
        self.wait_until(lambda: "[black] > isready" in logs)
        old = controller.black_player
        controller.new_game_from_settings({"black_player": "AI", "white_player": "Human"})
        controller.new_game_from_settings({"black_player": "Human", "white_player": "Human"})
        self.assertTrue(old.is_busy)
        self.assertIn("回収中", window.status_label.text())
        release.touch()
        self.wait_until(lambda: controller.match_controller.state == GameState.WAIT_HUMAN)
        self.assertFalse(old.is_busy)
        self.assertFalse(any("> go" in line or "AIエラー" in line for line in logs))

    def test_close_while_preparing_cancels_pending_new_game(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                release = self.release_file()
                window, controller, logs = self.start_gui_match("gated_ready", "normal", release=release)
                try:
                    self.wait_until(lambda: "[black] > isready" in logs)
                    old = (controller.black_player, controller.white_player)
                    if replace:
                        controller.new_game_from_settings({
                            "black_player": "AI", "white_player": "Human", "black_engine_path": PYTHON,
                        })
                    window.close()
                    controller.new_game()
                finally:
                    release.touch()
                    self.wait_until(lambda: not window.isVisible())
                self.assertEqual((controller.black_player, controller.white_player), old)
                self.assertFalse(any(player.is_busy for player in old))
                self.assertFalse(any("> go" in line for line in logs))

    def test_initialization_failure_reaps_other_engine_without_starting(self):
        window, controller, logs = self.start_gui_match("normal", "no_ready", initialization_ms=700)
        self.wait_until(lambda: "WAIT_READY_OK" in window.status_label.text() and not controller._engines)
        self.assertIn("[black] > usinewgame", logs)
        self.assertIn("[black] > quit", logs)
        self.assertIsNone(controller.match_clock.turn_started_at)
        self.assertFalse(any("> go" in line or "> gameover" in line for line in logs))

    def test_idle_engine_failure_stops_match_and_reaps_peer(self):
        release = self.release_file()
        window, controller, logs = self.start_gui_match("hold", "idle_exit", release=release)
        self.addCleanup(release.touch)
        self.wait_until(lambda: any("[black] < info string searching" in line for line in logs))
        release.touch()
        self.wait_until(lambda: controller.match_controller.is_ended() and not controller._engines)
        self.assertIn("後手 AIエラー", window.status_label.text())
        self.assertIn("[black] > stop", logs)
        self.assertFalse(any("> gameover" in line for line in logs))

    def test_timeout_drains_bestmove_before_notifying_each_side(self):
        _, controller, logs = self.start_gui_match(
            "hold", "normal", time_mode="byoyomi", lose_on_time=True,
            black_byoyomi_ms=30000, white_byoyomi_ms=30000,
        )
        self.wait_until(lambda: any("[black] < info string searching" in line for line in logs))
        controller.match_clock.turn_started_at -= 31
        self.assertTrue(controller.check_timeout())
        self.wait_until(lambda: not controller._engines)
        self.assertEqual(controller.position.get_move_history(), [])
        black_sequence = ["[black] > stop", "[black] < bestmove K*1f",
                          "[black] > gameover lose", "[black] > quit"]
        indexes = [logs.index(line) for line in black_sequence]
        self.assertEqual(indexes, sorted(indexes))
        self.assertLess(logs.index("[white] > gameover win"), logs.index("[white] > quit"))

    def test_gui_uses_its_clock_when_the_communication_timeout_arrives_first(self):
        for lose_on_time in (True, False):
            with self.subTest(lose_on_time=lose_on_time):
                gui_time = Mock(return_value=0.0)
                worker_time = Mock(return_value=0)
                with (patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=gui_time)),
                      patch("source.engine.usi_transport.perf_counter_ns", worker_time)):
                    window, controller, logs = self.start_gui_match(
                        "hold", "normal", time_mode="byoyomi", lose_on_time=lose_on_time,
                        black_byoyomi_ms=125, white_byoyomi_ms=500,
                    )
                    window.clock_timer.stop()
                    player = controller.black_player
                    self.wait_until(lambda: any("探索応答期限: go 送信から 30000 ms" in line
                                                for line in logs if line.startswith("[black]")))
                    request = controller.match_controller._active_search
                    gui_time.return_value = 0.126
                    worker_time.return_value = 30_000_000_000
                    player._worker._transport._check_deadline()
                    self.wait_until(lambda: not controller._engines)
                    self.assertEqual(controller.position.get_move_history(), [])
                    self.assertFalse(player.is_busy)
                    self.assertEqual(logs.count("[black] > stop"), 1)
                    self.assertEqual(logs.count("[black] > quit"), 1)
                    self.assertEqual(sum("通信エラー: USI 応答期限切れ: SEARCHING" in line for line in logs), 1)
                    if lose_on_time:
                        self.assertIn("先手 時間切れ", window.status_label.text())
                        sequence = ("[black] > stop", "[black] < bestmove K*1f",
                                    "[black] > gameover lose", "[black] > quit")
                        self.assertEqual([logs.index(line) for line in sequence],
                                         sorted(logs.index(line) for line in sequence))
                        self.assertEqual(logs.count("[white] > gameover win"), 1)
                        self.assertTrue(any(line.startswith("[対局終了] 先手 時間切れ") for line in logs))
                    else:
                        self.assertIn("先手 AIエラー", window.status_label.text())
                        self.assertFalse(any("> gameover" in line for line in logs))
                        self.assertTrue(any(line.startswith("[対局終了] 先手 AIエラー") for line in logs))

                    controller.new_game_from_settings({"black_player": "Human", "white_player": "Human"})
                    controller._on_engine_failure(player, request, "遅延した通信エラー")
                    self.assertFalse(controller.match_controller.submit_ai_move(
                        request, Move(None, "6f", drop_piece="K"),
                    ))
                    self.assertEqual(controller.match_controller.state, GameState.WAIT_HUMAN)

    def test_time_already_expired_at_dispatch_does_not_start_a_search(self):
        for elapsed, should_search in ((0.0, True), (0.001, False)):
            with self.subTest(elapsed=elapsed):
                monotonic = Mock(return_value=0.0)
                match = MatchController()
                player = AIPlayer("black", "fixture")
                searches = []
                player._search_requested.connect(searches.append)
                match.setup_players(player, Mock(is_human=True))
                match.set_match_clock(MatchClock({"time_mode": "byoyomi", "lose_on_time": True}))

                def build_position():
                    monotonic.return_value = elapsed
                    return "position startpos"

                with (patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=monotonic)),
                      patch.object(match, "get_position_command", side_effect=build_position)):
                    match.new_game()
                self.assertEqual(bool(searches), should_search)
                self.assertEqual(match.is_ended(), not should_search)
                if should_search:
                    self.assertEqual(searches[0].go_command, "go btime 0 wtime 0 byoyomi 0")

    def test_queued_bestmove_arbitrates_both_deadlines_before_committing(self):
        cases = (
            (124, -1, False, True, False, "move"),
            (125, -1, True, True, False, "move"),
            (126, -1, False, True, False, "white"),
            (126, -1, True, True, False, "white"),
            (125, -1, False, True, True, "white"),
            (126, -1, True, False, False, "move"),
            (125, 0, False, True, False, None),
            (124, 1, True, True, False, None),
            (126, 0, False, True, False, "white"),
            (126, 1, True, True, False, "white"),
            (126, 0, True, False, False, None),
        )
        for case in cases:
            with self.subTest(case=case):
                self.check_queued_bestmove(*case)

    def check_queued_bestmove(self, elapsed_ms, worker_delta_ns, timer_first, lose_on_time, during_move, outcome):
        release = self.release_file()
        use_gui_time = Mock(return_value=0.0)
        use_worker_time = Mock(return_value=0)
        with (patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=use_gui_time)),
              patch("source.engine.usi_transport.perf_counter_ns", use_worker_time)):
            window, controller, logs = self.start_gui_match(
                "gated_move", None, release=release, time_mode="increment", lose_on_time=lose_on_time,
                black_increment_ms=125, white_increment_ms=500,
                black_search_settings=SearchSettings(SearchMode.MOVETIME, 300),
            )
            window.clock_timer.stop()
            match = controller.match_controller
            results = []
            game_over = match.on_game_over

            def record_result(result):
                results.append(result)
                game_over(result)

            match.on_game_over = record_result
            try:
                self.wait_until(lambda: any("< info string searching" in line for line in logs))
                request = match._active_search
                player = controller.black_player
                use_worker_time.return_value = 30_000_000_000 + worker_delta_ns
                release.touch()
                self.assertTrue(wait_for_transport_event(player._worker._transport, Kind.BESTMOVE if worker_delta_ns < 0 else Kind.ERROR))

                # The worker has queued its signal while the GUI clock is still at zero.
                self.assertTrue(match.is_current_search(request))
                self.assertEqual(window.move_list_widget.count(), 0)
                use_gui_time.return_value = elapsed_ms / 1000
                do_move = controller.position.do_move

                def finish_validation_late(move):
                    applied = do_move(move)
                    use_gui_time.return_value = 0.126
                    return applied

                with patch.object(controller.position, "do_move",
                                  side_effect=finish_validation_late if during_move else do_move):
                    if timer_first:
                        window._update_clock_label()
                    self.wait_until(lambda: match.state != GameState.WAIT_AI)
                    window._update_clock_label()

                expected = Position()
                if outcome == "move":
                    self.assertTrue(expected.do_move(Move(None, "6f", drop_piece="K")))
                    self.assertEqual(match.state, GameState.WAIT_HUMAN)
                    self.assertEqual(results, [])
                    self.assertEqual(controller.match_clock.remaining_ms["black"], max(0, 125 - elapsed_ms))
                    self.assertIs(controller.black_player, player)
                    self.assertTrue(player.is_busy)
                    self.assertEqual(match._clock_history, [{"black": 0, "white": 0}])
                else:
                    self.wait_until(lambda: not controller._engines)
                    self.assertEqual(results, [outcome])
                    self.assertEqual(match._clock_history, [])
                    self.assertFalse(player.is_busy)
                    self.assertIsNone(controller.match_clock.turn_started_at)
                    if outcome == "white":
                        self.assertIn("先手 時間切れ", window.status_label.text())
                        self.assertIn("先手: 0ms", window.clock_label.text())
                        self.assertEqual(logs.count("[black] > gameover lose"), 1)
                    else:
                        self.assertIn("AIエラー", window.status_label.text())
                        self.assertFalse(any("> gameover" in line for line in logs))
                self.assertEqual(match.position.get_board(), expected.get_board())
                self.assertEqual(match.position.get_hands(), expected.get_hands())
                self.assertEqual(match.current_side(), expected.get_side_to_move())
                self.assertEqual(match.position.get_move_history(), expected.get_move_history())
                self.assertEqual(window.move_list_widget.count(), len(expected.get_move_history()))
            finally:
                release.touch()
                window.close()
                self.wait_until(lambda: not window.isVisible())

    def observe_position_cancellation(self, action, *, pause_at="after_position"):
        write_reached = Event()
        release_worker = Event()
        sent_after_shutdown = []
        send = MatchTransport._send
        gui_time = Mock(return_value=0.0)
        pause_prefix = {"after_position": "position ", "after_go": "go "}.get(pause_at)

        def pause_after_write(worker, stream, command):
            if pause_at == "before_go" and command.startswith("go "):
                write_reached.set()
                release_worker.wait(4)
            send(worker, stream, command)
            if command.startswith("go ") and worker.cancelled.is_set():
                sent_after_shutdown.append(command)
            if pause_prefix is not None and command.startswith(pause_prefix):
                write_reached.set()
                release_worker.wait(4)

        with (patch.object(MatchTransport, "_send", pause_after_write),
              patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=gui_time))):
            window, controller, logs = self.start_gui_match(
                "hold", None, time_mode="byoyomi", lose_on_time=True,
                black_byoyomi_ms=125, white_byoyomi_ms=500,
            )
            window.clock_timer.stop()
            old_player = controller.black_player
            old_position = controller.position
            try:
                self.wait_until(write_reached.is_set)
                request = controller.match_controller._active_search
                if action == "interrupt":
                    window.interrupt_match_action.trigger()
                elif action == "replace":
                    controller.new_game_from_settings({"time_mode": "none"})
                elif action == "close":
                    window.close()
                else:
                    gui_time.return_value = 0.126
                    window._update_clock_label()
                self.assertTrue(old_player._closing.is_set())
                self.assertTrue(old_player.is_busy)
                self.assertTrue(controller.is_ended())
                self.assertEqual(old_position.get_move_history(), [])
                release_worker.set()
                self.wait_until(lambda: not controller._engines)
                self.assertFalse(old_player.is_busy)
                self.assertEqual(old_position.get_move_history(), [])
                self.assertEqual(window.move_list_widget.count(), 0)
                if action == "replace":
                    self.wait_until(lambda: controller.match_controller.state == GameState.WAIT_HUMAN)
                    self.assertIsNot(controller.position, old_position)
                self.assertFalse(controller.match_controller.submit_ai_move(request, Move(None, "6f", drop_piece="K")))
                old_player._on_error(request, "late engine error")
                if action == "replace":
                    self.assertEqual(controller.match_controller.state, GameState.WAIT_HUMAN)
                go_count = 1 if pause_at == "after_go" else len(sent_after_shutdown)
                self.assertEqual(sum(line.startswith("[black] > go ") for line in logs), go_count)
                self.assertEqual(logs.count("[black] > stop"), go_count)
                self.assertEqual(sum(line.startswith("[black] 探索応答期限:") for line in logs), go_count)
                self.assertEqual(logs.count("[black] > quit"), 1)
                if go_count:
                    stop = logs.index("[black] > stop")
                    bestmove = logs.index("[black] < bestmove K*1f")
                    quit_command = logs.index("[black] > quit")
                    self.assertLess(stop, bestmove)
                    self.assertLess(bestmove, quit_command)
                self.assertEqual(logs.count("[black] > gameover lose"), int(action == "clock"))
                self.assertEqual(sum(line.startswith("[対局終了]") for line in logs), 1)
                return sent_after_shutdown
            finally:
                release_worker.set()
                window.close()
                self.wait_until(lambda: not window.isVisible())

    def test_cancelling_between_position_and_go_keeps_the_old_match_and_reaps_once(self):
        for action in ("interrupt", "replace", "close", "clock"):
            with self.subTest(action=action):
                self.observe_position_cancellation(action)

    def test_cancelling_just_after_go_is_written_stops_that_search_once(self):
        self.assertEqual(self.observe_position_cancellation("close", pause_at="after_go"), [])

    def test_cancelling_after_the_final_flag_check_stops_the_in_flight_go(self):
        self.assertEqual(self.observe_position_cancellation("close", pause_at="before_go"),
                         ["go btime 0 wtime 0 byoyomi 125"])

    def test_cancelling_between_position_and_go_does_not_dispatch_go(self):
        results = {action: self.observe_position_cancellation(action)
                   for action in ("interrupt", "replace", "close", "clock")}
        self.assertEqual(results, dict.fromkeys(results, []))

    def test_process_exit_near_bestmove_does_not_duplicate_adjudication(self):
        for stopping in (False, True):
            with self.subTest(stopping=stopping):
                worker_time = Mock(return_value=0)
                mode = "stop_reply_then_exit" if stopping else "move_then_exit"
                with patch("source.engine.usi_transport.perf_counter_ns", worker_time):
                    window, controller, logs = self.start_gui_match(mode, None, time_mode="none")
                    player = controller.black_player
                    if stopping:
                        self.wait_until(lambda: any("探索応答期限: go 送信から 30000 ms" in line for line in logs))
                        worker_time.return_value = 30_000_000_000
                        player._worker._transport._check_deadline()
                    self.wait_until(lambda: not controller._engines)
                    self.assertTrue(controller.is_ended())
                    self.assertFalse(player.is_busy)
                    self.assertIn("AIエラー", window.status_label.text())
                    self.assertEqual(sum("通信エラー:" in line for line in logs), 1)
                    self.assertEqual(sum(line.startswith("[対局終了]") for line in logs), 1)
                    self.assertFalse(any("> gameover" in line for line in logs))
                    self.assertEqual(len(controller.position.get_move_history()), 0 if stopping else 1)

    def test_first_gui_ending_reason_is_preserved_for_late_operations(self):
        for timer_first in (False, True):
            for action in ("interrupt", "replace", "close"):
                with self.subTest(timer_first=timer_first, action=action):
                    gui_time = Mock(return_value=0.0)
                    with patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=gui_time)):
                        window, controller, logs = self.start_gui_match(
                            "hold", "normal", time_mode="byoyomi", lose_on_time=True,
                            black_byoyomi_ms=125, white_byoyomi_ms=500,
                            black_search_settings=SearchSettings(SearchMode.NODES, 372_000),
                        )
                        window.clock_timer.stop()
                        self.wait_until(lambda: any("[black] < info string searching" in line for line in logs))
                        original_position = controller.position
                        players = (controller.black_player, controller.white_player)
                        active_request = controller.match_controller._active_search
                        gui_time.return_value = 0.126
                        if timer_first:
                            window._update_clock_label()
                        if action == "replace":
                            controller.new_game_from_settings({"time_mode": "none"})
                        elif action == "close":
                            window.close()
                        else:
                            controller.interrupt_match()
                        controller.interrupt_match()
                        self.assertFalse(controller.check_timeout())
                        self.wait_until(lambda: all(not player.is_busy for player in players))
                        if action == "replace":
                            self.wait_until(lambda: controller.match_controller.state == GameState.WAIT_HUMAN)
                        elif action == "close":
                            self.wait_until(lambda: not window.isVisible())
                        self.assertFalse(controller.match_controller.submit_ai_move(
                            active_request, Move(None, "6f", drop_piece="K"),
                        ))
                        self.assertEqual(original_position.get_move_history(), [])
                        endings = [line for line in logs if line.startswith("[対局終了]")]
                        self.assertEqual(len(endings), 1)
                        if timer_first:
                            self.assertIn("先手 時間切れ", endings[0])
                        else:
                            reason = "GUIを終了" if action == "close" else "対局を中断"
                            self.assertIn(reason, endings[0])
                        self.assertEqual(logs.count("[black] > stop"), 1)
                        for side, outcome in (("black", "lose"), ("white", "win")):
                            quit_command = f"[{side}] > quit"
                            result_command = f"[{side}] > gameover {outcome}"
                            self.assertEqual(logs.count(quit_command), 1)
                            self.assertEqual(logs.count(result_command), int(timer_first))
                            if timer_first:
                                self.assertLess(logs.index(result_command), logs.index(quit_command))

    def test_long_search_operations_reap_or_start_only_the_last_requested_match(self):
        for setting in (
            SearchSettings(SearchMode.CLOCK), SearchSettings(SearchMode.DEPTH, 245),
            SearchSettings(SearchMode.NODES, 2_147_483_647), SearchSettings(SearchMode.MOVETIME, 60_000),
        ):
            for action in ("interrupt", "replace", "close", "replace then close"):
                with self.subTest(mode=setting.mode, action=action):
                    self.check_long_search_operation(setting, action)

    def check_long_search_operation(self, setting, action):
        window, controller, logs = self.start_gui_match(
            "hold", None, time_mode="main_time", main_time_min=5, lose_on_time=True,
            black_search_settings=setting,
        )
        try:
            match = controller.match_controller
            self.wait_until(lambda: any("[black] < info string searching" in line for line in logs))
            player = controller.black_player
            match_id = match._match_id
            old_position = controller.position
            snapshot = (old_position.get_board().copy(), deepcopy(old_position.get_hands()),
                        old_position.get_move_history(), old_position.get_side_to_move())
            request = match._active_search
            if action.startswith("replace"):
                controller.new_game_from_settings({
                    "black_player": "AI", "black_engine_path": PYTHON,
                    "black_search_settings": SearchSettings(SearchMode.NODES, 372_000),
                })
                controller.new_game_from_settings({"time_mode": "main_time", "main_time_min": 2})
                self.assertTrue(player.is_busy)
                self.assertEqual(match._match_id, match_id)
            if action.endswith("close"):
                window.close()
            if action == "interrupt":
                window.interrupt_match_action.trigger()
                controller.interrupt_match()

            self.wait_until(lambda: not player.is_busy)
            if action == "replace":
                self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
                self.assertEqual(match._match_id, match_id + 1)
                self.assertEqual(controller.match_clock.remaining_ms, {"black": 120_000, "white": 120_000})
            else:
                self.assertTrue(match.is_ended())
                self.assertEqual(match._match_id, match_id)
                self.assertIsNone(controller.match_clock.turn_started_at)
            self.assertEqual(
                (old_position.get_board(), old_position.get_hands(), old_position.get_move_history(),
                 old_position.get_side_to_move()),
                snapshot,
            )
            self.assertFalse(match.submit_ai_move(request, Move(None, "6f", drop_piece="K")))
            controller._on_engine_failure(player, request, "old engine notification")
            if action == "replace":
                self.assertEqual(match.state, GameState.WAIT_HUMAN)
            self.assertEqual(logs.count("[black] > stop"), 1)
            self.assertEqual(logs.count("[black] > quit"), 1)
            self.assertEqual(logs.count("[black] > usinewgame"), 1)
            self.assertFalse(any("> gameover" in line for line in logs))
        finally:
            window.close()
            self.wait_until(lambda: not window.isVisible())

    def test_resign_notifies_each_engine_and_reaps_once(self):
        for loser in ("black", "white"):
            with self.subTest(loser=loser):
                black, white = ("resign", "normal") if loser == "black" else ("normal", "resign")
                window, controller, logs = self.start_gui_match(black, white, time_mode="none")
                match = controller.match_controller
                self.assertFalse(window.resign_action.isEnabled())
                self.wait_until(lambda: match.is_ended() and not controller._engines)
                self.assertEqual(match.result.reason, EndReason.RESIGNATION)
                self.assertEqual(match.result.side, loser)
                self.assertEqual(len(match.position.get_move_history()), int(loser == "white"))
                for side in ("black", "white"):
                    outcome = "lose" if side == loser else "win"
                    self.assertEqual(logs.count(f"[{side}] > gameover {outcome}"), 1)
                    self.assertEqual(logs.count(f"[{side}] > quit"), 1)

    def test_resignation_followed_by_process_exit_keeps_result(self):
        _, controller, logs = self.start_gui_match("resign_exit", None, time_mode="none")
        match = controller.match_controller
        self.wait_until(lambda: match.is_ended() and not controller._engines)
        self.assertEqual(match.result.reason, EndReason.RESIGNATION)
        self.assertEqual(match.result.outcome, MatchOutcome.WHITE_WIN)
        self.assertTrue(any("gameover 未送信" in line or line == "[black] > gameover lose" for line in logs))
        self.assertEqual(sum(line.startswith("[対局終了]") for line in logs), 1)

    def test_exit_before_gui_delivery_records_unsent_gameover(self):
        release = self.release_file()
        with self.subTest("exit before delivery"):
            _, controller, logs = self.start_gui_match("gated_resign_exit", None, release=release, time_mode="none")
            match = controller.match_controller
            self.wait_until(lambda: match.state == GameState.WAIT_AI)
            release.touch()
            self.assertTrue(wait_for_transport_event(controller.black_player._worker._transport, Kind.FINISHED, 4))
            self.assertIsNone(match.result)
            self.wait_until(lambda: match.is_ended() and not controller._engines)
        self.assertEqual(match.result.reason, EndReason.RESIGNATION)
        self.assertTrue(any("gameover 未送信" in line for line in logs))
        self.assertNotIn("[black] > gameover lose", logs)

    def test_gui_clock_expires_before_queued_resignation_is_delivered(self):
        gui_time = Mock(return_value=0.0)
        published = Event()
        allow_response = Event()
        handle_bestmove = MatchTransport._receive

        def observe_bestmove(worker, line, received):
            if line == "bestmove resign":
                allow_response.wait(4)
            handle_bestmove(worker, line, received)
            if line == "bestmove resign":
                published.set()

        with (patch.object(MatchTransport, "_receive", observe_bestmove),
              patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=gui_time))):
            window, controller, logs = self.start_gui_match(
                "resign", None, time_mode="byoyomi", lose_on_time=True, black_byoyomi_ms=100,
            )
            window.clock_timer.stop()
            match = controller.match_controller
            self.wait_until(lambda: match.state == GameState.WAIT_AI)
            allow_response.set()
            self.assertTrue(published.wait(3))
            gui_time.return_value = 0.101
            self.wait_until(lambda: match.is_ended() and not controller._engines)
            self.assertEqual(match.result.reason, EndReason.TIMEOUT)
            self.assertEqual(logs.count("[black] > gameover lose"), 1)
            self.assertEqual(len(match.position.get_move_history()), 0)

    def test_stop_resignation_does_not_replace_ending(self):
        for operation in ("interrupt", "new", "close"):
            with self.subTest(operation=operation):
                window, controller, logs = self.start_gui_match("stop_resign", None, time_mode="none")
                match = controller.match_controller
                self.wait_until(lambda: any("> go " in line for line in logs))
                if operation == "interrupt":
                    controller.interrupt_match()
                elif operation == "new":
                    controller.new_game_from_settings({"time_mode": "none"})
                else:
                    window.close()
                self.wait_until(lambda: not controller._engines)
                if operation == "new":
                    self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
                    self.assertIsNone(match.result)
                else:
                    self.assertEqual(match.result.reason, EndReason.INTERRUPTED)
                self.assertEqual(len(match.position.get_move_history()), 0)
                self.assertTrue(any("< bestmove resign" in line for line in logs))
                self.assertFalse(any("> gameover " in line for line in logs))

    def test_legal_format_and_technical_errors_have_different_outcomes(self):
        for mode in ("illegal", "out_of_board", "win"):
            with self.subTest(mode=mode):
                _, controller, logs = self.start_gui_match(mode, "normal", time_mode="none")
                match = controller.match_controller
                self.wait_until(lambda: match.is_ended() and not controller._engines)
                self.assertEqual(len(match.position.get_move_history()), 0)
                if mode == "illegal":
                    self.assertEqual(match.result.reason, EndReason.ILLEGAL_MOVE)
                    self.assertEqual(match.result.outcome, MatchOutcome.WHITE_WIN)
                    self.assertEqual(logs.count("[black] > gameover lose"), 1)
                    self.assertEqual(logs.count("[white] > gameover win"), 1)
                else:
                    self.assertEqual(match.result.reason, EndReason.ENGINE_ERROR)
                    self.assertEqual(match.result.outcome, MatchOutcome.NO_OUTCOME)
                    self.assertFalse(any("> gameover " in line for line in logs))

    def test_undo_after_ai_resignation_starts_new_engine(self):
        window, controller, logs = self.start_gui_match("resign_after_two", None, time_mode="none")
        match = controller.match_controller
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        self.assertTrue(window.resign_action.isEnabled())
        old_player = controller._engines["black"]
        before_id = match._match_id
        self.assertTrue(match.submit_move(Move(None, "6a", drop_piece="K")))
        self.assertFalse(window.resign_action.isEnabled())
        self.wait_until(lambda: match.is_ended())
        self.assertEqual(match.result.reason, EndReason.RESIGNATION)
        self.assertEqual(len(match.position.get_move_history()), 2)
        controller.undo_move()
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN and match._match_id != before_id)
        self.assertIsNone(match.result)
        self.assertEqual(len(match.position.get_move_history()), 1)
        self.assertIsNot(controller._engines["black"], old_player)
        self.assertFalse(old_player.is_busy)
        self.assertEqual(logs.count("[black] > gameover lose"), 1)

    def test_mutual_entry_notifies_outcomes_and_reaps(self):
        for pawns, outcomes in ((4, ("lose", "win")), (6, ("draw", "draw")),
                                (8, ("win", "lose")), (None, (None, None))):
            with self.subTest(pawns=pawns):
                position = contested_position(pawns if pawns is not None else 6)
                if pawns is None:
                    position.hands["black"].update(P=7, G=0)
                _, controller, logs = self.start_gui_match(
                    "impasse_black", "impasse_white", position=position, time_mode="none",
                    mutual_entry_enabled=True, mutual_entry_plies=2, impasse_scoring_enabled=True,
                )
                match = controller.match_controller
                self.wait_until(lambda: match.is_ended() and not controller._engines)
                self.assertEqual(match.result.reason, EndReason.MUTUAL_ENTRY)
                self.assertEqual(len(position.move_history), 2)
                self.assertIsNone(match.match_clock.current_side)
                self.assertEqual(sum(" > go " in line for line in logs), 2)
                for side, outcome in zip(("black", "white"), outcomes):
                    notices = [line for line in logs if line.startswith(f"[{side}] > gameover ")]
                    self.assertEqual(notices, [] if outcome is None else [f"[{side}] > gameover {outcome}"])
                    self.assertEqual(logs.count(f"[{side}] > quit"), 1)

    def test_mutual_entry_two_ply_undo_restores_clock_and_end_settings(self):
        position = contested_position()
        _, controller, _ = self.start_gui_match(
            None, "impasse_white", position=position, time_mode="increment",
            black_main_time_min=1, white_main_time_min=1,
            black_increment_ms=100, white_increment_ms=100, lose_on_time=True,
            mutual_entry_enabled=True, mutual_entry_plies=2, impasse_scoring_enabled=True,
        )
        match = controller.match_controller
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        old_engine = controller._engines["white"]
        settings = match.end_settings
        baseline = (position.get_board(), position.get_hands(), match.match_clock.snapshot_remaining())
        self.assertTrue(match.submit_move(Move("6b", "5b")))
        self.wait_until(lambda: match.is_ended() and not controller._engines)
        before_id = match._match_id
        controller.undo_move()
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN and match._match_id > before_id)
        self.assertEqual((position.get_board(), position.get_hands(), match.match_clock.snapshot_remaining()),
                         baseline)
        self.assertIs(match.end_settings, settings)
        self.assertEqual(match.repetition_history.mutual_entry_plies, 0)
        self.assertEqual(match.repetition_history.occurrences(position.repetition_key()), (0,))
        self.assertIsNot(controller._engines["white"], old_engine)
        self.assertTrue(match.submit_move(Move("6b", "5b")))
        self.wait_until(lambda: match.is_ended() and not controller._engines)
        self.assertEqual(match.result.reason, EndReason.MUTUAL_ENTRY)

    def test_invalid_end_settings_and_copy_during_reap(self):
        _, controller, logs = self.start_gui_match("hold", None, time_mode="none")
        match = controller.match_controller
        self.wait_until(lambda: any("> go " in line for line in logs))
        old_id = match._match_id
        request = match._active_search
        with self.assertRaises(ValueError):
            controller.new_game_from_settings({"impasse_threshold": True})
        self.assertEqual(match._match_id, old_id)
        self.assertEqual(match._active_search, request)
        self.assertIsNone(match.result)
        settings = {"mutual_entry_enabled": True, "mutual_entry_plies": 5}
        controller.new_game_from_settings(settings)
        settings["mutual_entry_plies"] = 1000
        self.wait_until(lambda: match._match_id != old_id and match.state == GameState.WAIT_HUMAN)
        self.assertEqual(match.end_settings.mutual_entry_plies, 5)
        controller.new_game_from_settings({})
        self.assertFalse(match.end_settings.mutual_entry_enabled)

    def test_automatic_rematch_limit_and_repeated_real_engine_reaping(self):
        _, controller, logs = self.start_gui_match(
            "repetition", "repetition", time_mode="none", automatic_restart=True, restart_limit=3,
            repetition_adjudication=Adjudication.RESTART,
        )
        match = controller.match_controller
        old_players = []
        completed = match.on_game_over

        def observe(result):
            old_players.extend(controller._engines.values())
            completed(result)

        match.on_game_over = observe
        self.wait_until(lambda: len(controller.finished_matches) == 3 and match.is_ended()
                        and not controller._engines and not controller.rematch_pending)
        records = controller.finished_matches
        self.assertEqual(controller._automatic_restarts, 3)
        self.assertEqual(len({record.series_id for record in records}), 1)
        self.assertEqual([record.plies for record in records], [28, 28, 28])
        self.assertEqual(len({record.match_id for record in records} | {match._match_id}), 4)
        self.assertEqual(len(old_players), 8)
        self.assertTrue(all(not player.is_busy for player in old_players))
        self.assertIn("上限", controller._status_text)
        for side in ("black", "white"):
            self.assertEqual(logs.count(f"[{side}] > gameover draw"), 4)
            self.assertEqual(logs.count(f"[{side}] > quit"), 4)
        old = SearchRequest(records[-1].match_id, match._search_id, "black")
        self.assertFalse(match.submit_ai_move(old, Move(None, "6f", drop_piece="K")))
        controller.new_game_from_settings({})
        self.assertEqual(controller.finished_matches, ())
        self.assertEqual(controller._automatic_restarts, 0)

    def test_rematch_cannot_start_during_reaping_and_user_actions_win(
        self, operations=("cancel", "undo", "new", "close"),
    ):
        for operation in operations:
            with self.subTest(operation=operation):
                reached_quit, release_quit = Event(), Event()
                send_quit = MatchTransport._send

                def delay_quit(worker, stream, command):
                    if command == "quit":
                        reached_quit.set()
                        release_quit.wait(4)
                    send_quit(worker, stream, command)

                with patch.object(MatchTransport, "_send", delay_quit):
                    window, controller, _ = self.start_gui_match(
                        "repetition", "repetition", time_mode="none", automatic_restart=True,
                        repetition_adjudication=Adjudication.RESTART,
                    )
                    match = controller.match_controller
                    try:
                        self.wait_until(reached_quit.is_set)
                        old_id = match._match_id
                        request = controller._pending_rematch
                        self.assertIsNotNone(request)
                        self.assertFalse(controller._can_start_rematch(request))
                        if operation == "new":
                            controller.new_game_from_settings({})
                        elif operation == "undo":
                            controller.undo_move()
                        elif operation == "close":
                            window.close()
                        else:
                            controller.interrupt_match()
                        self.assertFalse(controller.rematch_pending)
                    finally:
                        release_quit.set()
                    if operation == "undo":
                        # The fixture plays the same final move again after undo.
                        self.wait_until(lambda: match._match_id > old_id)
                        self.assertEqual(controller.finished_matches, ())
                        window.close()
                        self.wait_until(lambda: not controller._engines)
                    else:
                        self.wait_until(lambda: not controller._engines)
                        self.assertEqual(controller.finished_matches, ())
                        if operation != "new":
                            self.assertEqual(match.result.outcome, MatchOutcome.DRAW)

    def test_forced_rematch_reaping_and_next_engine_start_failure_keep_old_result(self):
        _, controller, logs = self.start_gui_match(
            "repetition_ignore_quit", "repetition", time_mode="none", automatic_restart=True,
            repetition_adjudication=Adjudication.RESTART,
        )
        match = controller.match_controller
        begin = controller._begin_new_game
        old_players = tuple(controller._engines.values())

        def fail_next_engine(settings, *args, **kwargs):
            self.assertTrue(all(not player.is_busy for player in old_players))
            self.assertTrue(any("quit timeout. kill process." in line for line in logs))
            return begin(settings | {"black_engine_path": str(FIXTURE / "missing.exe")}, *args, **kwargs)

        with patch.object(controller, "_begin_new_game", side_effect=fail_next_engine):
            self.wait_until(lambda: controller.finished_matches and match.is_ended() and not controller._engines)
        record, = controller.finished_matches
        self.assertEqual(record.result.reason, EndReason.REPETITION)
        self.assertEqual(record.result.outcome, MatchOutcome.DRAW)
        self.assertEqual(record.plies, 28)
        self.assertNotEqual(match._match_id, record.match_id)
        self.assertEqual(match.result.reason, EndReason.ENGINE_ERROR)

    def test_repetition_results_are_reported_once_and_engines_reap(self):
        for mode, reason, plies, outcomes in (
            ("repetition", EndReason.REPETITION, 28, ("draw", "draw")),
            ("perpetual_check", EndReason.PERPETUAL_CHECK, 117, ("win", "lose")),
        ):
            with self.subTest(mode=mode):
                _, controller, logs = self.start_gui_match(mode, mode, time_mode="none")
                match = controller.match_controller
                players = tuple(controller._engines.values())
                self.wait_until(lambda: match.is_ended() and not controller._engines)
                self.assertEqual(match.result.reason, reason)
                self.assertEqual(len(match.position.move_history), plies)
                self.assertEqual(sum(" > go " in line for line in logs), plies)
                self.assertEqual(sum(line.startswith("[対局終了]") for line in logs), 1)
                self.assertIsNone(match.match_clock.current_side)
                self.assertTrue(all(not player.is_busy for player in players))
                result = match.result
                entries = len(match.repetition_history)
                loser_turn = SearchRequest(match._match_id, match._search_id, match.current_side())
                self.assertFalse(match.submit_ai_resignation(loser_turn))
                self.assertFalse(match.submit_ai_move(loser_turn, Move(None, "1a", drop_piece="P")))
                self.assertIs(match.result, result)
                self.assertEqual(len(match.repetition_history), entries)
                for side, outcome in zip(("black", "white"), outcomes):
                    self.assertEqual(logs.count(f"[{side}] > gameover {outcome}"), 1)
                    self.assertEqual(logs.count(f"[{side}] > quit"), 1)

    def test_normal_termination_notifies_winner_and_loser_once(self):
        for loser, expected_moves in (("white", 1), ("black", 2)):
            with self.subTest(loser=loser):
                _, controller, logs = self.start_gui_match("normal", "normal", time_mode="none")
                match = controller.match_controller
                with patch.object(match.position, "is_checkmate", side_effect=lambda side:
                                  side == loser and len(match.position.get_move_history()) == expected_moves):
                    self.wait_until(lambda: match.is_ended() and not controller._engines)
                self.assertEqual(len(match.position.get_move_history()), expected_moves)
                self.assertEqual(sum(line.startswith("[対局終了]") for line in logs), 1)
                for side in ("black", "white"):
                    outcome = "lose" if side == loser else "win"
                    result_command = f"[{side}] > gameover {outcome}"
                    quit_command = f"[{side}] > quit"
                    self.assertEqual(logs.count(result_command), 1)
                    self.assertEqual(logs.count(quit_command), 1)
                    self.assertLess(logs.index(result_command), logs.index(quit_command))
                self.assertFalse(any(line.endswith("> stop") for line in logs))

    def observe_delayed_stop_timer(self, timer_first):
        entered = Event()
        release_worker = Event()
        overdue = []
        handle_bestmove = MatchTransport._receive

        def pause_bestmove(worker, line, received):
            if worker.state is State.STOPPING and line.startswith("bestmove "):
                entered.set()
                release_worker.wait(4)
                overdue.append(worker.state is State.QUITTING and worker._failed)
                if timer_first:
                    worker._check_deadline()
            handle_bestmove(worker, line, received)

        gui_time = Mock(return_value=0.0)
        with (patch.object(MatchTransport, "_receive", pause_bestmove),
              patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=gui_time))):
            window, controller, logs = self.start_gui_match(
                "hold", None, stop_ms=100, time_mode="byoyomi", lose_on_time=True,
                black_byoyomi_ms=125, white_byoyomi_ms=500,
            )
            window.clock_timer.stop()
            try:
                self.wait_until(lambda: any("< info string searching" in line for line in logs))
                gui_time.return_value = 0.126
                window._update_clock_label()
                self.wait_until(entered.is_set)
                release_at = time.monotonic() + 0.15
                self.wait_until(lambda: time.monotonic() >= release_at)
                release_worker.set()
                self.wait_until(lambda: not controller._engines)
                self.assertEqual(overdue, [True])
                self.assertTrue(controller.is_ended())
                self.assertEqual(controller.position.get_move_history(), [])
                self.assertIsNone(controller.match_clock.turn_started_at)
                self.assertIn("先手 時間切れ", window.status_label.text())
                self.assertEqual(logs.count("[black] > stop"), 1)
                self.assertEqual(logs.count("[black] > quit"), 1)
                return logs.count("[black] > gameover lose")
            finally:
                release_worker.set()
                window.close()
                self.wait_until(lambda: not window.isVisible())

    def test_delayed_qt_stop_timer_reaps_without_changing_the_gui_result(self):
        for timer_first in (False, True):
            with self.subTest(timer_first=timer_first):
                self.assertEqual(self.observe_delayed_stop_timer(timer_first), 0)

    def test_operations_can_precede_delivery_of_a_queued_communication_timeout(self):
        for action in ("interrupt", "replace", "close"):
            with self.subTest(action=action):
                worker_time = Mock(return_value=0)
                with patch("source.engine.usi_transport.perf_counter_ns", worker_time):
                    window, controller, logs = self.start_gui_match(
                        "hold", None, time_mode="none",
                        black_search_settings=SearchSettings(SearchMode.NODES, 372_000, 60_000),
                    )
                    player = controller.black_player
                    self.wait_until(lambda: any("探索応答期限: go 送信から 60000 ms" in line for line in logs))
                    worker_time.return_value = 60_000_000_000
                    player._worker._transport._check_deadline()
                    self.assertTrue(wait_for_transport_event(player._worker._transport, Kind.ERROR))
                    self.assertEqual(controller.match_controller.state, GameState.WAIT_AI)
                    if action == "replace":
                        controller.new_game_from_settings({"time_mode": "none"})
                    elif action == "close":
                        window.close()
                    else:
                        window.interrupt_match_action.trigger()
                    self.wait_until(lambda: not player.is_busy)
                    if action == "replace":
                        self.wait_until(lambda: controller.match_controller.state == GameState.WAIT_HUMAN)
                    elif action == "close":
                        self.wait_until(lambda: not window.isVisible())
                    self.assertEqual(logs.count("[black] > stop"), 1)
                    self.assertEqual(logs.count("[black] > quit"), 1)
                    self.assertEqual(sum("通信エラー:" in line for line in logs), 1)
                    self.assertFalse(any("> gameover" in line for line in logs))
                    endings = [line for line in logs if line.startswith("[対局終了]")]
                    self.assertEqual(len(endings), 1)
                    self.assertIn("GUIを終了" if action == "close" else "対局を中断", endings[0])
                    self.assertEqual(controller.position.get_move_history(), [])

    def test_gui_close_cancels_a_resume_queued_while_the_old_engine_is_reaping(self):
        window, controller, logs = self.start_gui_match(None, "ignore_quit", time_mode="none")
        match = controller.match_controller
        player = controller.white_player
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        with patch.object(match.position, "is_checkmate", side_effect=lambda side:
                          side == "black" and len(match.position.get_move_history()) == 2):
            self.assertTrue(controller.submit_human_move(Move(None, "6f", drop_piece="K")))
            self.wait_until(match.is_ended)
        match_id = match._match_id
        controller.undo_move()
        self.assertIsNotNone(controller._after_reap)
        self.assertTrue(player.is_busy)
        window.close()
        self.wait_until(lambda: not window.isVisible())
        self.assertIsNone(controller._after_reap)
        self.assertEqual(match._match_id, match_id)
        self.assertFalse(player.is_busy)
        self.assertEqual(len(match.position.get_move_history()), 2)
        self.assertEqual(logs.count("[white] > usinewgame"), 1)

    def test_can_close_or_switch_matches_while_reaping_an_unresponsive_search(self):
        for close_window in (False, True):
            with self.subTest(close_window=close_window):
                worker_time = Mock(return_value=0)
                with patch("source.engine.usi_transport.perf_counter_ns", worker_time):
                    window, controller, logs = self.start_gui_match("no_stop", None, time_mode="none")
                    player = controller.black_player
                    self.wait_until(lambda: any("探索応答期限: go 送信から 30000 ms" in line for line in logs))
                    worker_time.return_value = 30_000_000_000
                    player._worker._transport._check_deadline()
                    self.wait_until(lambda: "[black] > stop" in logs and controller.is_ended())
                    self.assertTrue(player.is_busy)
                    if close_window:
                        window.close()
                    else:
                        controller.new_game_from_settings({"black_player": "Human", "white_player": "Human"})
                    worker_time.return_value += 1_000_000_000
                    player._worker._transport._check_deadline()
                    if close_window:
                        self.wait_until(lambda: not window.isVisible())
                    else:
                        self.wait_until(lambda: controller.match_controller.state == GameState.WAIT_HUMAN)
                    self.assertFalse(player.is_busy)
                    self.assertEqual(controller.position.get_move_history(), [])
                    self.assertEqual(logs.count("[black] > stop"), 1)
                    self.assertEqual(logs.count("[black] > quit"), 1)
                    self.assertFalse(any("> gameover" in line for line in logs))
                    self.assertTrue(any("gameover 未送信: stop の応答期限" in line for line in logs))

    def test_sends_each_seats_byoyomi_to_its_process(self):
        _, _, logs = self.start_gui_match(
            "normal", "normal", time_mode="byoyomi", black_byoyomi_ms=3500, white_byoyomi_ms=4750,
        )
        for side, milliseconds in (("black", 3500), ("white", 4750)):
            go = f"go btime 0 wtime 0 byoyomi {milliseconds}"
            self.wait_until(lambda: any(line.startswith(f"[{side}] < info string searching {go} pid=")
                                        for line in logs))
            self.assertIn(f"[{side}] > {go}", logs)

    def test_zero_budget_without_time_loss_logs_the_movetime_fallback(self):
        _, controller, logs = self.start_gui_match("normal", None, time_mode="main_time")
        self.wait_until(lambda: controller.match_controller.state == GameState.WAIT_HUMAN)
        self.assertEqual(len(controller.position.get_move_history()), 1)
        self.assertIn("[black] > go movetime 300", logs)
        self.assertTrue(any(line.startswith("[black] 手番の使用可能時間が0ms")
                            and "時間切れ負けが無効" in line for line in logs))

    def test_ai_seats_send_different_fixed_commands_and_response_limits(self):
        _, controller, logs = self.start_gui_match(
            "normal", "normal", time_mode="none",
            black_search_settings=SearchSettings(SearchMode.NODES, 372_000),
            white_search_settings=SearchSettings(SearchMode.MOVETIME, 300),
        )
        players = (controller.black_player, controller.white_player)
        threads = tuple(player._worker._transport for player in players)
        self.wait_until(lambda: len(controller.position.get_move_history()) >= 4)
        history = [move.to_usi() for move in controller.position.get_move_history()]
        all_pids = set()
        for seat, (side, selection, command, timeout_ms) in enumerate((
            ("black", "固定ノード数 372000", "go nodes 372000", 3_600_000),
            ("white", "固定思考時間 300ms", "go movetime 300", 30_000),
        )):
            info_prefix = f"[{side}] < info string searching {command} pid="
            pids = {line.removeprefix(info_prefix) for line in logs if line.startswith(info_prefix)}
            self.assertEqual(len(pids), 1)
            all_pids.update(pids)
            for command_name in ("usi", "isready", "usinewgame"):
                self.assertEqual(logs.count(f"[{side}] > {command_name}"), 1)
            position_and_go = [
                line for line in logs if line.startswith((f"[{side}] > position ", f"[{side}] > go "))
            ]
            expected = []
            for ply in (seat, seat + 2):
                moves = " moves " + " ".join(history[:ply]) if ply else ""
                expected.extend((f"[{side}] > position startpos{moves}", f"[{side}] > {command}"))
            self.assertEqual(position_and_go[:4], expected)
            self.assertIn(f"[{side}] 探索設定: {selection}", logs)
            self.assertTrue(any(line.startswith(f"[{side}] 探索応答期限: go 送信から {timeout_ms} ms")
                                for line in logs))
        self.assertEqual(len(all_pids), 2)
        self.assertEqual(tuple(player._worker._transport for player in players), threads)

    def test_invalid_match_settings_do_not_interrupt_an_active_fixed_search(self):
        _, controller, logs = self.start_gui_match(
            "hold", None, time_mode="none", black_search_settings=SearchSettings(SearchMode.NODES, 372_000),
        )
        self.wait_until(lambda: any("< info string searching" in line for line in logs))
        match = controller.match_controller
        player = controller.black_player
        request = match._active_search
        with self.assertRaisesRegex(ValueError, "対局設定は辞書"):
            controller.new_game_from_settings(None)
        for invalid in (None, False, {"mode": "nodes", "value": -1}, SearchSettings(SearchMode.CLOCK)):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "先手の探索設定"):
                    controller.new_game_from_settings({
                        "black_player": "AI", "black_engine_path": PYTHON, "time_mode": "none",
                        "black_search_settings": invalid,
                    })
                self.assertTrue(match.is_current_search(request))
                self.assertIs(controller.black_player, player)
                self.assertIsNone(controller._after_reap)
        self.assertNotIn("[black] > stop", logs)

    def test_untimed_human_match_ignores_unused_ai_settings(self):
        _, controller, _ = self.start_gui_match(
            None, None, time_mode="none", black_search_settings=False, white_search_settings=QObject(),
        )
        self.assertEqual(controller.match_controller.state, GameState.WAIT_HUMAN)
        self.assertNotIn("black_search_settings", controller._match_settings)
        self.assertNotIn("white_search_settings", controller._match_settings)

    def test_pending_new_match_keeps_the_requested_settings_after_the_caller_edits_them(self):
        _, controller, logs = self.start_gui_match(
            "hold", None, time_mode="none", black_search_settings=SearchSettings(SearchMode.DEPTH, 4),
        )
        self.wait_until(lambda: "[black] > go depth 4" in logs)
        old_player = controller.black_player
        settings = {
            "black_player": "AI", "white_player": "Human", "black_engine_path": PYTHON,
            "time_mode": "increment", "white_main_time_min": 2, "black_increment_ms": 300,
            "black_search_settings": SearchSettings(SearchMode.NODES, 372_000, 120_000),
            "white_search_settings": None,
        }
        controller.new_game_from_settings(settings)
        self.assertTrue(old_player.is_busy)
        settings.update(black_search_settings=SearchSettings(SearchMode.MOVETIME, 1), time_mode="none",
                        white_main_time_min=4, black_increment_ms=0, black_engine_path="")
        self.wait_until(lambda: "[black] > go nodes 372000" in logs)
        self.assertFalse(old_player.is_busy)
        self.assertEqual(controller.match_clock.time_mode, "increment")
        self.assertEqual(controller.match_clock.remaining_ms["white"], 120_000)
        self.assertEqual(controller.match_clock.increment_ms["black"], 300)
        self.assertTrue(any("送信から 120000 ms" in line for line in logs))

    def test_gui_time_loss_stops_an_unchanged_fixed_search(self):
        monotonic = Mock(return_value=0.0)
        with patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=monotonic)):
            _, controller, logs = self.start_gui_match(
                "hold", None, time_mode="byoyomi", black_byoyomi_ms=125, lose_on_time=True,
                black_search_settings=SearchSettings(SearchMode.MOVETIME, 300),
            )
            self.wait_until(lambda: any("< info string searching go movetime 300" in line for line in logs))
            monotonic.return_value = 0.126
            self.assertTrue(controller.check_timeout())
            self.wait_until(lambda: not controller._engines)
            self.assertEqual(controller.position.get_move_history(), [])
            self.assertEqual(controller.match_clock.visible_remaining_ms("black"), 0)
            self.assertIn("[black] > gameover lose", logs)
            self.assertTrue(any("先手 時間切れ" in line for line in logs if line.startswith("[対局終了]")))
            self.assertFalse(any("通信エラー" in line for line in logs))

    def test_fixed_node_search_uses_its_watchdog_and_recovers_after_expiry(self):
        worker_time = Mock(return_value=0)
        with patch("source.engine.usi_transport.perf_counter_ns", worker_time):
            _, controller, logs = self.start_gui_match(
                "hold", None, time_mode="none",
                black_search_settings=SearchSettings(SearchMode.NODES, 372_000, 60_000),
            )
            self.wait_until(lambda: any("< info string searching go nodes 372000" in line for line in logs))
            player = controller.black_player
            worker_time.return_value = 31_000_000_000
            player._worker._transport._check_deadline()
            self.assertEqual(controller.match_controller.state, GameState.WAIT_AI)
            worker_time.return_value = 60_000_000_000
            player._worker._transport._check_deadline()
            self.wait_until(lambda: not controller._engines)
            self.assertTrue(controller.is_ended())
            self.assertFalse(player.is_busy)
            self.assertEqual(controller.position.get_move_history(), [])
            self.assertTrue(any("AIエラー" in line for line in logs if line.startswith("[対局終了]")))
            self.assertEqual(logs.count("[black] > stop"), 1)
            self.assertEqual(logs.count("[black] > quit"), 1)
            self.assertFalse(any("> gameover" in line for line in logs))

    def test_interrupt_during_preparation_does_not_start_a_search(self):
        release = self.release_file()
        window, controller, logs = self.start_gui_match(
            "gated_ready", None, release=release, time_mode="none",
            black_search_settings=SearchSettings(SearchMode.DEPTH, 4),
        )
        self.addCleanup(release.touch)
        self.wait_until(lambda: "[black] > isready" in logs)
        self.assertTrue(window.interrupt_match_action.isEnabled())
        window.interrupt_match_action.trigger()
        release.touch()
        self.wait_until(lambda: not controller._engines)
        self.assertFalse(window.interrupt_match_action.isEnabled())
        self.assertIsNone(controller.match_clock.turn_started_at)
        self.assertTrue(controller.is_ended())
        self.assertFalse(any("> go " in line for line in logs))

    def test_fixed_search_settings_survive_live_undo_and_restarting_after_interrupt(self):
        release = self.release_file()
        release.touch()
        settings = SearchSettings(SearchMode.NODES, 372_000, 60_000)
        window, controller, logs = self.start_gui_match(
            None, "gated_move", release=release, time_mode="main_time", main_time_min=1,
            white_search_settings=settings,
        )
        self.addCleanup(release.touch)
        match = controller.match_controller
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        player = controller.white_player
        thread = player._worker._transport
        king = Move(None, "6f", drop_piece="K")
        self.assertTrue(controller.submit_human_move(king))
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        controller.undo_move()
        self.assertIs(controller.white_player._worker._transport, thread)
        self.assertEqual(controller.position.get_move_history(), [])
        self.assertTrue(controller.submit_human_move(king))
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        release.unlink()
        self.assertTrue(controller.submit_human_move(Move(None, "5f", drop_piece="G")))
        self.wait_until(lambda: sum("< info string searching go nodes 372000" in line for line in logs) == 3)
        history = controller.position.get_move_history().copy()
        board = controller.position.get_board().copy()
        old_match_id = match._match_id
        self.assertTrue(window.interrupt_match_action.isEnabled())
        window.interrupt_match_action.trigger()
        controller.interrupt_match()
        self.assertFalse(window.interrupt_match_action.isEnabled())
        self.assertIsNone(controller.match_clock.turn_started_at)
        self.assertTrue(controller.is_ended())
        release.touch()
        self.wait_until(lambda: not controller._engines)
        self.assertFalse(player.is_busy)
        self.assertEqual(controller.position.get_move_history(), history)
        self.assertEqual(controller.position.get_board(), board)
        self.assertEqual(window.move_list_widget.count(), len(history))
        self.assertEqual(logs.count("[対局終了] 対局を中断しました。"), 1)
        self.assertEqual(logs.count("[white] > stop"), 1)
        self.assertEqual(logs.count("[white] > quit"), 1)
        self.assertFalse(any("> gameover" in line for line in logs))

        controller.undo_move()
        # READY and the legacy log are drained separately by the GUI poller.
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN
                        and logs.count("[white] > usinewgame") == 2)
        self.assertGreater(match._match_id, old_match_id)
        self.assertEqual(controller.white_player.search_settings, settings)
        self.assertIsNot(controller.white_player, player)
        self.assertEqual(len(controller.position.get_move_history()), 2)
        self.assertEqual(logs.count("[white] > go nodes 372000"), 4)
        self.assertEqual(logs.count("[white] > usinewgame"), 2)
        self.assertTrue(window.interrupt_match_action.isEnabled())

    def test_normal_end_and_undo_reap_then_restore_clock_and_restart(self):
        window, controller, logs = self.start_gui_match(
            None, "ignore_quit", time_mode="main_time", black_main_time_min=1, white_main_time_min=1,
            white_search_settings=SearchSettings(SearchMode.DEPTH, 4),
        )
        match = controller.match_controller
        old = controller.white_player
        match_id = match._match_id
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        controller.match_clock.turn_started_at -= 2
        # Inject checkmate at the end of the second otherwise-legal placement.
        with patch.object(controller.position, "is_checkmate",
                          side_effect=lambda side: side == "black" and len(controller.position.move_history) == 2):
            self.assertTrue(controller.submit_human_move(Move(None, "6f", drop_piece="K")))
            old_request = match._active_search
            self.wait_until(match.is_ended)
        self.assertLess(controller.match_clock.remaining_ms["black"], 60_000)
        controller.undo_move()
        self.assertTrue(old.is_busy)
        self.assertIn("回収中", window.status_label.text())
        self.assertEqual(len(controller.position.get_move_history()), 2)
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN
                        and logs.count("[white] > usinewgame") == 2)
        self.assertFalse(old.is_busy)
        self.assertIsNot(controller.white_player, old)
        self.assertGreater(match._match_id, match_id)
        self.assertEqual(controller.position.get_move_history(), [])
        self.assertEqual(window.move_list_widget.count(), 0)
        self.assertEqual(controller.match_clock.remaining_ms, {"black": 60_000, "white": 60_000})
        self.assertEqual(controller.match_clock.current_side, "black")
        self.assertEqual(logs.count("[white] > usinewgame"), 2)
        self.assertLess(logs.index("[white] > gameover win"), logs.index("[white] > quit"))
        self.assertTrue(controller.submit_human_move(Move(None, "6f", drop_piece="K")))
        controller._on_engine_ready(old)
        controller._on_engine_failure(old, None, "late worker failure")
        controller._on_engine_idle(old)
        self.assertFalse(match.submit_ai_move(old_request, Move(None, "6a", drop_piece="K")))
        self.assertEqual(match.state, GameState.WAIT_AI)
        self.assertEqual(len(controller.position.get_move_history()), 1)
        self.wait_until(lambda: logs.count("[white] > go depth 4") == 2)

    def test_undo_during_match_reuses_engine(self):
        _, controller, logs = self.start_gui_match(None, "normal")
        match = controller.match_controller
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        thread = controller.white_player._worker._transport
        self.assertTrue(controller.submit_human_move(Move(None, "6f", drop_piece="K")))
        self.wait_until(lambda: len(controller.position.get_move_history()) == 2)
        controller.undo_move()
        self.assertEqual(controller.position.get_move_history(), [])
        self.assertIs(controller.white_player._worker._transport, thread)
        self.assertEqual(logs.count("[white] > usinewgame"), 1)

    def test_fischer_two_ply_undo_restores_banks_during_play_and_after_timeout(self):
        monotonic = Mock(return_value=0.0)
        clock_time = patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=monotonic))
        clock_time.start()
        self.addCleanup(clock_time.stop)
        release = self.release_file()
        window, controller, logs = self.start_gui_match(
            None, "gated_ready", release=release, time_mode="increment", lose_on_time=True,
            white_main_time_min=1, black_increment_ms=500, white_increment_ms=750,
        )
        match = controller.match_controller
        clock = controller.match_clock
        self.wait_until(lambda: "[white] > isready" in logs)
        self.assertIsNone(clock.turn_started_at)
        monotonic.return_value = 10.0
        release.touch()
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        self.assertEqual(clock.visible_remaining_ms("black"), 500)
        old_player = controller.white_player
        old_thread = old_player._worker._transport
        match_id = match._match_id

        monotonic.return_value = 10.125
        first_move = Move(None, "6f", drop_piece="K")
        self.assertTrue(controller.submit_human_move(first_move))
        monotonic.return_value = 10.375
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        balances_after_pair = {"black": 375, "white": 60_500}
        self.assertEqual(clock.remaining_ms, balances_after_pair)

        third_move = Move(None, "5f", drop_piece="G")
        monotonic.return_value = 10.5
        self.assertTrue(controller.submit_human_move(third_move))
        monotonic.return_value = 10.625
        controller.undo_move()
        self.assertEqual(clock.turn_started_at, 10.5)
        self.assertEqual(window.move_list_widget.count(), 3)
        monotonic.return_value = 10.75
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        monotonic.return_value = 10.875
        controller.undo_move()
        self.assertEqual(clock.remaining_ms, balances_after_pair)
        self.assertEqual(clock.visible_remaining_ms("black"), 875)
        self.assertEqual(window.move_list_widget.count(), 2)
        self.assertIs(controller.white_player._worker._transport, old_thread)

        monotonic.return_value = 11.0
        self.assertTrue(controller.submit_human_move(third_move))
        monotonic.return_value = 11.25
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        monotonic.return_value = 12.625
        self.assertTrue(controller.check_timeout())
        self.assertEqual(clock.visible_remaining_ms("black"), 0)
        release.unlink()
        controller.undo_move()
        self.wait_until(lambda: logs.count("[white] > isready") == 2)
        self.assertFalse(old_player.is_busy)
        self.assertGreater(match._match_id, match_id)
        self.assertEqual(match.state, GameState.PREPARING)
        self.assertEqual(clock.remaining_ms, balances_after_pair)
        self.assertEqual(window.move_list_widget.count(), 2)
        monotonic.return_value = 20.0
        self.assertIsNone(clock.turn_started_at)
        self.assertFalse(controller.check_timeout())
        release.touch()
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN
                        and logs.count("[white] > usinewgame") == 2)
        self.assertEqual(clock.turn_started_at, 20.0)
        self.assertEqual(clock.visible_remaining_ms("black"), 875)
        self.assertEqual(logs.count("[white] > usinewgame"), 2)
        self.assertEqual(
            [line for line in logs if line.startswith("[white] > go ")],
            ["[white] > go btime 375 wtime 60000 binc 500 winc 750"]
            + ["[white] > go btime 750 wtime 60500 binc 500 winc 750"] * 2,
        )
        monotonic.return_value = 20.125
        self.assertTrue(controller.submit_human_move(third_move))
        monotonic.return_value = 20.375
        self.wait_until(lambda: match.state == GameState.WAIT_HUMAN)
        self.assertEqual(logs.count("[white] > go btime 750 wtime 60500 binc 500 winc 750"), 3)
