import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, run_events_for, wait_for_qt
from source.controller.analysis_controller import AnalysisController, AnalysisEngine, AnalysisState, AnalysisTarget
from source.core.position import Position
from source.engine.ai_worker import EngineTimeouts
from source.engine.search_info import SearchPosition
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings, SearchMode
from source.engine.usi_parser import BestMoveKind, move_from_usi
from source.gui.main_window import MainWindow


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "analysis_engine.py"
HISTORY = json.loads((FIXTURE.parents[2] / "stage4-results/history.json").read_text())
MULTIPV = "name MultiPV type spin default 1 min 1 max 800"
INFINITE = AnalysisSearchSettings(AnalysisSearchMode.INFINITE)
DEPTH = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 2)
ENABLE_WDL = "setoption name RokuRokuShowWDL value true"


def target(ply):
    position = Position(keep_undo=False)
    for token in HISTORY[:ply]:
        if not position.do_move(move_from_usi(token)):
            raise AssertionError(token)
    moves = " moves " + " ".join(HISTORY[:ply]) if ply else ""
    return AnalysisTarget("position startpos" + moves, SearchPosition.capture(position), ply,
                          ply + 1 if ply < 12 else ply - 11)


class AnalysisSettingsTest(unittest.TestCase):
    def test_defaults_and_all_limits(self):
        self.assertEqual(AnalysisSearchSettings().multipv, 3)
        self.assertEqual(AnalysisSearchSettings().limits(), ("go movetime 1000", 30_000))
        self.assertEqual(DEPTH.limits(), ("go depth 2", 3_600_000))
        self.assertEqual(AnalysisSearchSettings(AnalysisSearchMode.NODES, 10, 8, 60_000).limits(),
                         ("go nodes 10", 60_000))
        self.assertEqual(INFINITE.limits(), ("go infinite", None))

    def test_invalid_settings_and_multiline_position_are_rejected(self):
        for settings in ({"mode": SearchMode.CLOCK}, {"multipv": 9}, {"multipv": True}, {"value": 0},
                         {"mode": AnalysisSearchMode.INFINITE, "response_limit_ms": 60_000}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                AnalysisSearchSettings(**settings)
        with self.assertRaises(ValueError):
            AnalysisTarget("position startpos\ngo infinite", target(0).position, 0)


class AnalysisControllerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = TemporaryDirectory(prefix="roku-analysis-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.gate = self.root / "gate"
        self.log = self.root / "usi.txt"
        self.controller = AnalysisController(
            timeouts=EngineTimeouts(initialization_ms=1200, search_ms=20, stop_ms=550, quit_ms=250), debounce_ms=20,
        )
        self.addCleanup(self.cleanup_controller)

    def wait(self, predicate, seconds=6):
        self.assertTrue(wait_for_qt(predicate, seconds=seconds),
                        f"state={self.controller.state} error={self.controller.error} commands={self.commands()}")

    def cleanup_controller(self):
        self.gate.touch()
        self.controller.close()
        self.wait(lambda: not self.controller.busy)

    def engine(self, mode="normal", option=MULTIPV, log=None):
        return AnalysisEngine(sys._base_executable, ("-u", str(FIXTURE), str(log or self.log),
                                                    str(self.gate), mode, option))

    def commands(self, log=None):
        path = log or self.log
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def open(self, *, mode="normal", option=MULTIPV, settings=AnalysisSearchSettings(), ply=0):
        self.assertTrue(self.controller.open(self.engine(mode, option), target(ply), settings=settings))

    def wait_state(self, state):
        self.wait(lambda: self.controller.state is state)

    def test_handshake_and_results_then_natural_completion_restarts_on_target_change(self):
        self.open()
        self.wait_state(AnalysisState.COMPLETE)
        result = self.controller.result()
        pid = self.controller.pid
        capability = self.controller.capabilities
        self.assertEqual(capability.candidate_count, 3)
        self.assertEqual(capability.multipv_option.maximum, 800)
        self.assertEqual(self.commands(), ["usi", "setoption name MultiPV value 3", "isready", "usinewgame",
                                           "position startpos", "go movetime 1000"])
        self.assertEqual([row.rank for row in result.update.snapshot.candidates], [1, 2, 3])
        self.assertEqual(result.update.snapshot.progress.nodes, 90)
        self.assertEqual(result.update.snapshot.candidates[1].latest_pair.info.progress.depth, 3)
        self.assertEqual(result.update.reply.move.to_usi(), HISTORY[0])
        self.controller.set_target(target(13))
        self.assertIsNone(self.controller.result())
        self.wait_state(AnalysisState.COMPLETE)
        current = self.controller.result()
        self.assertEqual(self.controller.pid, pid)
        self.assertEqual(current.request.engine_generation, result.request.engine_generation)
        self.assertGreater(current.request.position_revision, result.request.position_revision)
        self.assertGreater(current.request.search_id, result.request.search_id)
        self.assertEqual(current.update.snapshot.candidates[0].latest_score.black_score.value, -113)
        self.assertNotIn("stop", self.commands())

    def test_analysis_negotiates_wdl_alongside_multipv_and_keeps_the_valid_pv(self):
        self.open(mode="wdl_illegal_pv")
        self.wait_state(AnalysisState.COMPLETE)
        self.assertTrue(self.controller.capabilities.wdl_enabled)
        self.assertEqual(self.commands()[:4], ["usi", "setoption name MultiPV value 3", ENABLE_WDL, "isready"])
        result = self.controller.result()
        first, second, third = result.update.snapshot.candidates
        self.assertIs(first.latest_wdl, first.latest_pair)
        self.assertEqual(first.latest_wdl.info.pv, (HISTORY[0],))
        self.assertEqual(first.latest_wdl.black_score.value, 100)
        self.assertEqual(first.latest_wdl.black_wdl.win, 650)
        self.assertEqual(result.update.snapshot.context.engine.generation, result.request.engine_generation)
        self.assertIsNone(second.latest_wdl)
        self.assertIsNone(third.latest_wdl)
        self.assertEqual(result.update.reply.move.to_usi(), HISTORY[0])

    def test_unsolicited_wdl_and_invalid_declarations_leave_evaluation_and_pv_working(self):
        for mode in ("wdl_unsolicited", "wdl_duplicate", "wdl_wrong_default"):
            with self.subTest(mode=mode):
                log = self.root / (mode + ".txt")
                self.assertTrue(self.controller.open(self.engine(mode=mode, log=log), target(0)))
                self.wait_state(AnalysisState.COMPLETE)
                self.assertFalse(self.controller.capabilities.wdl_enabled)
                self.assertNotIn(ENABLE_WDL, self.commands(log))
                first = self.controller.result().update.snapshot.candidates[0]
                self.assertIsNone(first.latest_wdl)
                self.assertIsNone(first.latest_pair.info.wdl)
                self.assertEqual(first.latest_pair.black_score.value, 100)
                self.assertEqual(first.latest_pair.info.pv, (HISTORY[0],))
                self.cleanup_controller()

    def test_retarget_ignores_wdl_emitted_while_draining_the_old_search(self):
        self.open(mode="wdl_stop", settings=INFINITE)
        self.wait(lambda: self.controller.result() is not None and self.controller.result().update.snapshot.candidates)
        old = self.controller.result()
        self.assertEqual(old.update.snapshot.candidates[0].latest_wdl.black_wdl.model_id, "calibrated.1")
        self.controller.set_target(target(13))
        self.assertIsNone(self.controller.result())
        self.wait(lambda: self.controller.result() is not None and self.controller.result().update.snapshot.candidates)
        current = self.controller.result()
        self.assertEqual(self.commands().count("stop"), 1)
        self.assertEqual(self.commands().count(ENABLE_WDL), 1)
        self.assertGreater(current.request.search_id, old.request.search_id)
        self.assertEqual(current.request.engine_generation, old.request.engine_generation)
        self.assertEqual(current.update.snapshot.context.position, target(13).position)
        self.assertEqual(current.update.snapshot.candidates[0].latest_pair.black_score.value, -113)
        self.assertIsNone(current.update.snapshot.candidates[0].latest_wdl)

    def test_multipv_negotiation_and_single_candidate_fallback(self):
        cases = (
            ("absent", 1, None),
            ("name MultiPV type spin default nope min 1 max 8", 1, None),
            ("name MultiPV type spin default 9 min 9 max 12", 1, None),
            ("name MultiPV type spin default 2 min 1 max 2", 2, "setoption name MultiPV value 2"),
            ("name multipv type spin default 4 min 4 max 8", 4, "setoption name multipv value 4"),
            ("name MultiPV type spin default 0 min -1 max 4", 3, "setoption name MultiPV value 3"),
        )
        previous_session = 0
        for index, (option, expected, setoption) in enumerate(cases):
            with self.subTest(option=option):
                log = self.root / f"options-{index}.txt"
                self.assertTrue(self.controller.open(self.engine(option=option, log=log), target(0)))
                self.wait_state(AnalysisState.COMPLETE)
                result = self.controller.result()
                self.assertGreater(result.request.session_id, previous_session)
                previous_session = result.request.session_id
                self.assertEqual(self.controller.capabilities.candidate_count, expected)
                self.assertEqual([row.rank for row in result.update.snapshot.candidates],
                                 list(range(1, min(expected, 3) + 1)))
                self.assertEqual([line for line in self.commands(log) if line.startswith("setoption")],
                                 [setoption] if setoption else [])
                self.controller.close()
                self.wait_state(AnalysisState.IDLE)

    def test_coalesces_replacements_waiting_for_stop_and_discards_old_info(self):
        self.open(mode="delay_stop", settings=INFINITE)
        self.wait(lambda: "go infinite" in self.commands() and self.controller.result().update.snapshot.candidates)
        original = self.controller.result().request
        pid = self.controller.pid
        self.controller.set_target(target(1))
        self.wait(lambda: "stop" in self.commands())
        for ply in (2, 3, 4, 11, 13):
            self.controller.set_target(target(ply))
        self.assertIsNone(self.controller.result())
        self.assertEqual(self.controller.state, AnalysisState.STOPPING)
        self.assertEqual(self.commands().count("go infinite"), 1)
        self.gate.touch()
        self.wait(lambda: self.controller.result() is not None and self.controller.result().update.snapshot.candidates)
        self.assertEqual(self.commands().count("stop"), 1)
        self.assertEqual([line for line in self.commands() if line.startswith("position")],
                         [target(0).position_command, target(13).position_command])
        result = self.controller.result()
        self.assertEqual(result.request.search_id, original.search_id + 1)
        self.assertEqual(result.update.snapshot.progress.depth, 4)
        self.assertIsNone(result.update.reply)
        self.assertEqual(self.controller.pid, pid)

    def test_bestmove_already_queued_when_replacement_requests_stop(self):
        self.open(mode="race", settings=DEPTH)
        self.wait(lambda: "go depth 2" in self.commands())
        first = self.controller.result().request
        worker_completed = Event()
        self.controller._worker.analysis_finished.connect(lambda _request: worker_completed.set(),
                                                           Qt.ConnectionType.DirectConnection)
        self.gate.touch()
        self.assertTrue(worker_completed.wait(3))
        self.controller.set_target(target(1))
        self.assertIsNone(self.controller.result())
        self.wait_state(AnalysisState.COMPLETE)
        self.assertNotIn("stop", self.commands())
        result = self.controller.result()
        self.assertNotEqual(result.request, first)
        self.assertEqual(result.update.reply.move.to_usi(), HISTORY[1])

    def test_explicit_stop_rejects_a_bestmove_queued_for_delivery(self):
        self.open(mode="race", settings=DEPTH)
        self.wait(lambda: "go depth 2" in self.commands())
        worker_completed = Event()
        self.controller._worker.analysis_finished.connect(lambda _request: worker_completed.set(),
                                                           Qt.ConnectionType.DirectConnection)
        self.gate.touch()
        self.assertTrue(worker_completed.wait(3))
        self.controller.stop()
        self.wait_state(AnalysisState.STOPPED)
        self.assertIsNone(self.controller.result().update.reply)
        self.assertEqual(self.commands().count("go depth 2"), 1)

    def test_explicit_stop_freezes_result_and_requires_manual_start_after_moving(self):
        self.open(settings=INFINITE)
        self.wait(lambda: self.controller.result() is not None and self.controller.result().update.snapshot.candidates)
        run_events_for(50)
        self.assertEqual(self.controller.state, AnalysisState.SEARCHING)
        first = self.controller.result().request
        pid = self.controller.pid
        self.controller.stop()
        self.wait_state(AnalysisState.STOPPED)
        self.assertEqual(self.controller.result().request, first)
        self.assertIsNone(self.controller.result().update.reply)
        self.controller.set_target(target(2))
        run_events_for(65)
        self.assertEqual(self.commands().count("go infinite"), 1)
        self.assertIsNone(self.controller.result())
        self.assertTrue(self.controller.start())
        self.wait(lambda: self.commands().count("go infinite") == 2)
        self.assertEqual(self.controller.pid, pid)
        self.assertEqual(self.controller.result().update.snapshot.context.confirmed_plies, 2)

    def test_stop_before_ready_and_close_before_pending_search(self):
        self.open(settings=INFINITE)
        self.controller.stop()
        self.wait_state(AnalysisState.STOPPED)
        self.assertFalse(any(line.startswith("go ") or line == "stop" for line in self.commands()))
        self.controller.close()
        self.wait_state(AnalysisState.IDLE)
        self.open(mode="hold_ready", settings=INFINITE)
        self.wait(lambda: self.commands().count("isready") == 2)
        self.controller.close()
        self.wait_state(AnalysisState.IDLE)
        self.assertEqual(self.commands().count("quit"), 2)
        self.assertFalse(any(line.startswith("go ") for line in self.commands()))

    def test_search_limit_change_reuses_pid_and_engine_change_reinitializes(self):
        self.open(settings=INFINITE)
        self.wait(lambda: "go infinite" in self.commands())
        first = self.controller.result().request
        pid = self.controller.pid
        self.controller.configure(self.engine(), AnalysisSearchSettings(AnalysisSearchMode.NODES, 123))
        self.wait_state(AnalysisState.COMPLETE)
        self.assertEqual(self.controller.pid, pid)
        self.assertEqual(self.commands()[-3:], ["stop", "position startpos", "go nodes 123"])
        self.controller.configure(self.engine(), AnalysisSearchSettings(AnalysisSearchMode.INFINITE, multipv=7))
        self.wait(lambda: self.commands().count("go infinite") == 2)
        new = self.controller.result().request
        self.assertGreater(new.engine_generation, first.engine_generation)
        self.assertEqual(new.session_id, first.session_id)
        self.assertEqual(self.controller.capabilities.candidate_count, 7)
        self.assertEqual(self.commands()[-7:], ["quit", "usi", "setoption name MultiPV value 7", "isready",
                                                "usinewgame", "position startpos", "go infinite"])
        self.assertNotEqual(self.controller.pid, pid)

    def test_reconfigure_while_searching_reaps_before_initializing_the_latest_engine(self):
        self.open(mode="crash_stop", settings=INFINITE)
        self.wait(lambda: "go infinite" in self.commands())
        old = self.controller.result().request
        next_log = self.root / "reconfigured.txt"
        unused_log = self.root / "obsolete-engine.txt"
        self.controller.configure(self.engine(log=unused_log), DEPTH)
        self.controller.configure(self.engine(log=next_log), AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 3, 8))
        self.controller.set_target(target(12))
        self.wait_state(AnalysisState.COMPLETE)
        result = self.controller.result()
        self.assertEqual(result.request.session_id, old.session_id)
        self.assertEqual(result.request.engine_generation, old.engine_generation + 1)
        self.assertEqual(result.update.reply.move.to_usi(), HISTORY[12])
        self.assertEqual([row.rank for row in result.update.snapshot.candidates], [1, 2, 3, 8])
        self.assertIsNone(self.controller.error)
        self.assertEqual(self.commands()[-1], "stop")
        self.assertEqual(self.commands(unused_log), [])
        self.assertEqual(self.commands(next_log), ["usi", "setoption name MultiPV value 8", "isready", "usinewgame",
                                                   target(12).position_command, "go depth 3"])

    def test_special_replies_are_results_and_illegal_pv_root_is_ignored(self):
        for mode, kind in (("resign", BestMoveKind.RESIGN), ("win", BestMoveKind.WIN),
                           ("invalid_pv", BestMoveKind.MOVE)):
            with self.subTest(mode=mode):
                self.open(mode=mode)
                self.wait_state(AnalysisState.COMPLETE)
                result = self.controller.result()
                self.assertEqual(result.update.reply.kind, kind)
                self.assertEqual(result.update.snapshot.progress.depth, 4)
                self.assertIsNone(self.controller.error)
                self.controller.close()
                self.wait_state(AnalysisState.IDLE)
        self.assertFalse(any(line.startswith("gameover") for line in self.commands()))

    def test_bad_responses_and_crash_fail_once_without_auto_restart(self):
        for mode in ("malformed", "outside", "illegal", "crash"):
            with self.subTest(mode=mode):
                self.open(mode=mode)
                self.wait_state(AnalysisState.FAILED)
                self.wait(lambda: not self.controller.busy)
                self.assertIsNone(self.controller.result())
                self.assertTrue(self.controller.error)
                commands = self.commands()
                self.controller.set_target(target(13))
                run_events_for(35)
                self.assertEqual(self.commands(), commands)
                self.controller.close()

    def test_initialization_timeout_and_manual_retry(self):
        self.open(mode="hold_ready")
        self.wait_state(AnalysisState.FAILED)
        self.wait(lambda: not self.controller.busy)
        self.assertIn("WAIT_READY_OK", self.controller.error)
        self.assertNotIn("position startpos", self.commands())
        self.controller.configure(self.engine(), DEPTH)
        self.assertTrue(self.controller.start())
        self.wait_state(AnalysisState.COMPLETE)
        self.assertEqual(self.commands().count("usi"), 2)

    def test_stop_deadline_and_error_from_replaced_request(self):
        for mode in ("ignore_stop", "crash_stop"):
            with self.subTest(mode=mode):
                self.open(mode=mode, settings=INFINITE)
                self.wait(lambda: self.commands().count("go infinite") > self.commands().count("stop"))
                self.controller.set_target(target(13))
                self.wait_state(AnalysisState.FAILED)
                self.wait(lambda: not self.controller.busy)
                self.assertIn("旧探索", self.controller.error)
                self.assertIsNone(self.controller.result())
                self.assertEqual(self.commands().count("go infinite"), self.commands().count("stop"))
                self.controller.close()

    def test_window_closes_with_analysis_and_original_match_has_no_side_effects(self):
        settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        window = MainWindow(kifu_settings=settings)
        window.show()

        def cleanup_window():
            window.close()
            self.wait(lambda: not window.isVisible() and not window.analysis_controller.busy)
            destroy_widgets(window, window.debug_window)

        self.addCleanup(cleanup_window)
        game = window.controller
        record = game.capture_match_record()
        clock = game.get_clock_display_text()
        evaluation = game.evaluation_history()
        self.assertTrue(window.analysis_controller.open(self.engine(), target(0), settings=INFINITE))
        self.wait(lambda: "go infinite" in self.commands())
        window.analysis_controller.set_target(target(13))
        self.wait(lambda: self.commands().count("go infinite") == 2)
        self.assertEqual(game.capture_match_record(), record)
        self.assertEqual(game.get_clock_display_text(), clock)
        self.assertEqual(game.evaluation_history(), evaluation)
        self.assertIsNone(game.game_result)
        self.assertFalse(window.file_actions.saves.busy)
        window.close()
        self.wait(lambda: not window.isVisible() and not window.analysis_controller.busy)
        self.assertEqual(self.commands()[-2:], ["stop", "quit"])
        self.assertTrue(game.match_controller.is_unstarted)

    def test_cannot_open_analysis_when_window_has_an_active_match(self):
        settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        window = MainWindow(kifu_settings=settings)
        window.show()

        def cleanup_window():
            window.close()
            self.wait(lambda: not window.isVisible())
            destroy_widgets(window, window.debug_window)

        self.addCleanup(cleanup_window)
        window.controller.new_game_from_settings({"black_player": "Human", "white_player": "Human",
                                                  "show_game_result": False})
        self.assertFalse(window.analysis_controller.open(self.engine(), target(0)))
        self.assertFalse(window.analysis_controller.busy)
        self.assertEqual(self.commands(), [])

    def test_analysis_after_a_timed_match_preserves_its_record_clock_and_result(self):
        settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        window = MainWindow(kifu_settings=settings)
        window.show()

        def cleanup_window():
            window.close()
            self.wait(lambda: not window.isVisible() and not window.analysis_controller.busy)
            destroy_widgets(window, window.debug_window)

        self.addCleanup(cleanup_window)
        game = window.controller
        game.new_game_from_settings({"black_player": "Human", "white_player": "Human", "time_mode": "main_time",
                                     "main_time_min": 5, "show_game_result": False})
        self.assertTrue(game.submit_human_move(move_from_usi(HISTORY[0])))
        game.interrupt_match()
        record = game.capture_match_record()
        balance = game.match_clock.snapshot_remaining()
        result = game.game_result
        history = game.evaluation_history()
        self.assertIsNotNone(result)
        self.assertTrue(window.analysis_controller.open(self.engine(mode="win"), target(13), settings=DEPTH))
        self.wait(lambda: window.analysis_controller.state is AnalysisState.COMPLETE)
        self.assertEqual(window.analysis_controller.result().update.reply.kind, BestMoveKind.WIN)
        self.assertEqual(game.capture_match_record(), record)
        self.assertEqual(game.match_clock.snapshot_remaining(), balance)
        self.assertIsNone(game.match_clock.current_side)
        self.assertEqual(game.game_result, result)
        self.assertEqual(game.evaluation_history(), history)
        self.assertFalse(window.file_actions.saves.busy)
