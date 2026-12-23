from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from source.controller.analysis_controller import AnalysisEngine
from source.controller.record_analysis_controller import RecordAnalysisController, RecordAnalysisState
from source.engine.ai_worker import EngineTimeouts
from source.engine.search_info import CentipawnScore, MateScore, SearchInfoAccumulator, SearchUpdate
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.usi_parser import ScoreBound, USIParser, move_from_usi
from source.kifu.analysis_session import AnalysisSession
from source.kifu.record_analysis import (
    PositionAnalysis, PositionAnalysisStatus, RecordAnalysis, RecordAnalysisRange, RecordAnalysisScope,
)
from source.kifu.replay import ReplayCancelled, ReplaySession, prepare_replay
from qt_test_support import run_events_for, wait_for_qt
from test_analysis_controller import ENABLE_WDL, FIXTURE, MULTIPV, target
from test_analysis_session import HISTORY, MATE_HISTORY, context, history_replay, old_replay
from test_ki2_reader import standard_document
from test_placement_files import placement_capture


def between(first, last):
    return RecordAnalysisRange(RecordAnalysisScope.RANGE, first, last)


class RecordAnalysisTest(unittest.TestCase):
    def test_scopes_include_shared_boundary_once_and_limit_legacy_and_placement_only(self):
        prepared = history_replay(games_plies=14).prepared
        self.assertEqual(RecordAnalysis(prepared).plies, range(15))
        self.assertEqual(RecordAnalysis(prepared, RecordAnalysisRange(RecordAnalysisScope.PLACEMENT)).plies, range(13))
        self.assertEqual(RecordAnalysis(prepared, RecordAnalysisRange(RecordAnalysisScope.BATTLE)).plies, range(12, 15))
        self.assertEqual(RecordAnalysis(prepared, between(12, 12)).plies, range(12, 13))

        partial = prepare_replay(placement_capture(prepared.record.placement.moves[:2]))
        self.assertEqual(RecordAnalysis(partial, RecordAnalysisRange(RecordAnalysisScope.PLACEMENT)).plies, range(3))
        with self.assertRaisesRegex(ValueError, "対局フェーズ"):
            RecordAnalysis(partial, RecordAnalysisRange(RecordAnalysisScope.BATTLE))

        old = old_replay(standard_document(moves="▲６四歩 △１三歩")).prepared
        self.assertEqual(RecordAnalysis(old).plies, range(3))
        self.assertEqual(RecordAnalysis(old, RecordAnalysisRange(RecordAnalysisScope.BATTLE)).plies, range(3))
        with self.assertRaisesRegex(ValueError, "配置順未記録"):
            RecordAnalysis(old, RecordAnalysisRange(RecordAnalysisScope.PLACEMENT))

    def test_reversed_out_of_bounds_and_unlimited_requests_are_rejected(self):
        prepared = history_replay().prepared
        for selection in (between(12, 11), between(0, 17), between(-1, 0), between(True, 1)):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                RecordAnalysis(prepared, selection)
        with self.assertRaises(ValueError):
            RecordAnalysis(prepared, settings=AnalysisSearchSettings(AnalysisSearchMode.INFINITE))

    def test_move_comparison_and_delta_use_recorded_neighbor_and_exact_cp(self):
        analysis = RecordAnalysis(history_replay().prepared, between(11, 14))
        self.assertIs(analysis.result(10).status, PositionAnalysisStatus.OUT_OF_SCOPE)
        self.assertIs(analysis.result(11).status, PositionAnalysisStatus.PENDING)
        first = PositionAnalysis(PositionAnalysisStatus.COMPLETE, CentipawnScore(450, ScoreBound.EXACT), 8,
                                 USIParser.parse_bestmove(HISTORY[11]))
        second = PositionAnalysis(PositionAnalysisStatus.COMPLETE, CentipawnScore(80, ScoreBound.EXACT), 4,
                                  USIParser.parse_bestmove("5e5d"))
        analysis.store_result(11, first)
        self.assertIsNone(analysis.evaluation_change(11))
        analysis.store_result(12, second)
        analysis.store_result(13, PositionAnalysis(PositionAnalysisStatus.COMPLETE, MateScore("black", 3, ScoreBound.EXACT)))
        analysis.store_result(14, PositionAnalysis(PositionAnalysisStatus.COMPLETE, CentipawnScore(30, ScoreBound.LOWER)))
        self.assertTrue(analysis.matches_best_move(11))
        self.assertFalse(analysis.matches_best_move(12))
        self.assertIsNone(analysis.matches_best_move(13))
        self.assertIsNone(analysis.actual_move(16))
        self.assertEqual(analysis.evaluation_change(11), -370)
        self.assertIsNone(analysis.evaluation_change(12))
        self.assertIsNone(analysis.evaluation_change(13))
        self.assertIsNone(analysis.evaluation_change(14))
        self.assertEqual(analysis.processed_count, 4)
        with self.assertRaises(ValueError):
            analysis.store_result(11, first)

    def test_final_score_and_bound_use_their_own_depth_and_pv_stays_paired(self):
        session = AnalysisSession(history_replay(13))
        accumulator = SearchInfoAccumulator(context(session))
        move = HISTORY[13]
        accumulator.update(USIParser.parse_info(f"depth 6 score cp 120 pv {move}"))
        accumulator.update(USIParser.parse_info("depth 7 score cp 200 lowerbound"))
        accumulator.update(USIParser.parse_info("depth 8 nodes 42"))
        reply = USIParser.parse_bestmove(move)
        result = PositionAnalysis.from_update(SearchUpdate(accumulator.snapshot(), reply))
        self.assertEqual((result.score, result.depth), (CentipawnScore(-200, ScoreBound.UPPER), 7))
        self.assertEqual((result.candidates[0].score, result.candidates[0].pv, result.candidates[0].progress.depth),
                         (CentipawnScore(-120, ScoreBound.EXACT), move, 6))
        with self.assertRaises(ValueError):
            PositionAnalysis.from_update(SearchUpdate(accumulator.snapshot()))

    def test_cancelling_prefix_verification_allows_the_same_target_to_be_completed(self):
        session = AnalysisSession(history_replay(13))
        remaining = iter((False, False, False, True))
        with self.assertRaises(ReplayCancelled):
            session.availability(cancelled=lambda: next(remaining))
        self.assertEqual(session.availability().position_command, target(13).position_command)


class RecordAnalysisControllerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = TemporaryDirectory(prefix="roku-record-analysis-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.gate = self.root / "gate"
        self.log = self.root / "usi.txt"
        self.controller = RecordAnalysisController(
            timeouts=EngineTimeouts(initialization_ms=1600, stop_ms=700, quit_ms=300),
        )
        self.addCleanup(self.close_controller)

    def close_controller(self):
        self.controller.close()
        self.wait(lambda: self.controller.state is RecordAnalysisState.IDLE and not self.controller.busy)

    def commands(self, prefix=""):
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [line for line in lines if line.startswith(prefix)]

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=6),
                        f"{self.controller.state} {self.controller.error} {self.commands()}")

    def wait_complete(self):
        self.wait(lambda: self.controller.state is RecordAnalysisState.COMPLETE and not self.controller.busy)

    def open(self, replay=None, *, mode="normal", selection=RecordAnalysisRange(), settings=AnalysisSearchSettings()):
        replay = replay if replay is not None else history_replay(games_plies=13)
        engine = AnalysisEngine(sys._base_executable, ("-u", str(FIXTURE), str(self.log), str(self.gate), mode, MULTIPV))
        self.assertTrue(self.controller.open(replay.prepared, engine, selection=selection, settings=settings))

    def test_whole_record_uses_one_handshake_one_boundary_and_stable_viewer(self):
        replay = history_replay(2, games_plies=13)
        self.open(replay)
        self.wait(lambda: bool(self.commands("go ")))
        replay.seek(12)
        self.wait_complete()
        self.assertEqual(replay.ply, 12)
        self.assertEqual(self.commands("usi"), ["usi", "usinewgame"])
        self.assertEqual(self.commands("position"), [target(ply).position_command for ply in range(14)])
        self.assertEqual(self.commands("go "), ["go movetime 1000"] * 14)
        self.assertEqual(self.commands("quit"), ["quit"])
        self.assertEqual(self.commands("stop"), [])
        self.assertEqual(self.controller.engine_profile[1], 3)
        analysis = self.controller.analysis
        self.assertEqual(analysis.processed_count, 14)
        self.assertEqual(analysis.result(13).score.value, -113)
        self.assertEqual([candidate.rank for candidate in analysis.result(0).candidates], [1, 2, 3])
        self.assertEqual(analysis.actual_move(0), move_from_usi(HISTORY[0]))

    def test_record_analysis_negotiates_and_receives_wdl_at_each_root(self):
        updates = []
        self.controller._search.search_completed.connect(lambda result: updates.append(result.update.snapshot))
        self.open(mode="wdl", selection=between(11, 13))
        self.wait_complete()
        self.assertEqual(self.commands()[:4], ["usi", "setoption name MultiPV value 3", ENABLE_WDL, "isready"])
        self.assertEqual([snapshot.context.confirmed_plies for snapshot in updates], [11, 12, 13])
        self.assertEqual(len({snapshot.context.analysis_position_id for snapshot in updates}), 3)
        self.assertEqual(len({snapshot.context.search_id for snapshot in updates}), 3)
        self.assertEqual(len({snapshot.context.engine for snapshot in updates}), 1)
        for snapshot, (phase, side, wins) in zip(
            updates, (("placement", "white", 230), ("match", "black", 650), ("match", "white", 230)), strict=True,
        ):
            first, second, third = snapshot.candidates
            self.assertEqual(snapshot.context.position.side_to_move, side)
            self.assertEqual(first.latest_wdl.black_wdl.phase, phase)
            self.assertEqual(first.latest_wdl.black_wdl.win, wins)
            self.assertEqual(first.latest_wdl.black_wdl.draw, 120)
            self.assertIsNone(second.latest_wdl)
            self.assertIsNone(third.latest_wdl)
        self.assertEqual(self.controller.analysis.result(13).score.value, -113)

    def test_legacy_range_sends_sfen_and_only_known_moves_with_fixed_nodes(self):
        replay = history_replay(games_plies=14)
        source = replay.prepared.source
        legacy = ReplaySession(prepare_replay(replace(source, record=replace(source.record, placement=None))))
        base = AnalysisSession(legacy).availability().position_command
        self.open(legacy, selection=between(0, 1), settings=AnalysisSearchSettings(AnalysisSearchMode.NODES, 15))
        self.wait_complete()
        self.assertTrue(base.startswith("position sfen "))
        self.assertTrue(base.endswith(" b - 13"))
        self.assertEqual(self.commands("position"), [base, f"{base} moves {HISTORY[12]}"])
        self.assertEqual(self.commands("go "), ["go nodes 15"] * 2)
        self.assertIs(self.controller.analysis.result(2).status, PositionAnalysisStatus.OUT_OF_SCOPE)

    def test_stop_restarts_only_interrupted_position_on_the_same_engine(self):
        self.open(mode="record_stop_at_boundary", selection=between(11, 13),
                  settings=AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 2))
        self.wait(lambda: len(self.commands("go ")) == 2)
        analysis = self.controller.analysis
        committed = analysis.result(11)
        self.assertIs(committed.status, PositionAnalysisStatus.COMPLETE)
        self.controller.stop()
        self.assertFalse(self.controller.resume())
        self.controller.stop()
        self.wait(lambda: self.controller.state is RecordAnalysisState.PAUSED)
        self.assertIs(analysis.result(12).status, PositionAnalysisStatus.PENDING)
        self.assertEqual(self.controller.current_ply, 12)
        self.gate.touch()
        self.assertTrue(self.controller.resume())
        self.wait_complete()
        self.assertIs(analysis.result(11), committed)
        self.assertEqual(analysis.result(12).score.value, 112)
        self.assertEqual(self.commands("position"), [target(ply).position_command for ply in (11, 12, 12, 13)])
        self.assertEqual(self.commands("go "), ["go depth 2"] * 4)
        self.assertEqual(self.commands("stop"), ["stop"])
        self.assertEqual(self.commands("usi"), ["usi", "usinewgame"])

    def test_release_while_running_keeps_results_and_waits_for_explicit_resume(self):
        self.open(mode="record_stop_at_boundary", selection=between(11, 13))
        self.wait(lambda: len(self.commands("go ")) == 2)
        self.controller.stop(release_engine=True)
        self.wait(lambda: self.controller.state is RecordAnalysisState.PAUSED and not self.controller.busy)
        self.assertEqual(self.controller.analysis.processed_count, 1)
        run_events_for(25)
        self.assertEqual(len(self.commands("go ")), 2)
        self.gate.touch()
        self.assertTrue(self.controller.resume())
        self.wait_complete()
        self.assertEqual(self.commands("position"), [target(ply).position_command for ply in (11, 12, 12, 13)])
        self.assertEqual(self.commands("quit"), ["quit", "quit"])

    def test_resume_stops_before_searching_when_the_new_engine_reports_a_different_identity(self):
        self.open(mode="record_profile_change", selection=between(11, 13))
        self.wait(lambda: len(self.commands("go ")) == 2)
        self.controller.stop(release_engine=True)
        self.wait(lambda: self.controller.state is RecordAnalysisState.PAUSED and not self.controller.busy)
        self.gate.touch()
        self.assertTrue(self.controller.resume())
        self.wait(lambda: self.controller.state is RecordAnalysisState.FAILED and not self.controller.busy)
        self.assertIn("識別情報", self.controller.error)
        self.assertEqual(self.controller.analysis.processed_count, 1)
        self.assertIs(self.controller.analysis.result(12).status, PositionAnalysisStatus.PENDING)
        self.assertEqual(self.commands("position"), [target(ply).position_command for ply in (11, 12)])

    def test_stop_wins_over_completed_reply_that_is_still_queued(self):
        self.open(mode="race", selection=between(12, 13))
        self.wait(lambda: bool(self.commands("go ")))
        completed = Event()
        worker = self.controller._search._worker
        worker.analysis_finished.connect(lambda _: completed.set(), Qt.ConnectionType.DirectConnection)
        self.gate.touch()
        self.assertTrue(completed.wait(3))
        self.controller.stop()
        self.wait(lambda: self.controller.state is RecordAnalysisState.PAUSED)
        self.assertEqual(self.controller.analysis.processed_count, 0)
        self.assertEqual(self.commands("go "), ["go movetime 1000"])
        self.assertTrue(self.controller.resume())
        self.wait_complete()
        self.assertEqual(self.commands("position"), [target(ply).position_command for ply in (12, 12, 13)])
        self.assertEqual(self.commands("stop"), [])

    def test_crash_keeps_previous_result_fails_current_and_resumes_after_reaping(self):
        self.open(mode="record_crash_once", selection=between(11, 13))
        self.wait(lambda: self.controller.state is RecordAnalysisState.FAILED and not self.controller.busy)
        analysis = self.controller.analysis
        previous = analysis.result(11)
        self.assertIs(previous.status, PositionAnalysisStatus.COMPLETE)
        self.assertIs(analysis.result(12).status, PositionAnalysisStatus.FAILED)
        self.assertIn("予期せず終了", analysis.result(12).reason)
        self.assertIs(analysis.result(13).status, PositionAnalysisStatus.PENDING)
        self.assertEqual(self.commands("position"), [target(ply).position_command for ply in (11, 12)])
        self.assertTrue(self.controller.resume())
        self.wait_complete()
        self.assertIs(analysis.result(11), previous)
        self.assertIs(analysis.result(12).status, PositionAnalysisStatus.COMPLETE)
        self.assertEqual(self.commands("position"), [target(ply).position_command for ply in (11, 12, 12, 13)])

    def test_missing_score_is_a_completed_result_with_no_numeric_value(self):
        self.open(mode="record_no_score", selection=between(12, 13))
        self.wait_complete()
        analysis = self.controller.analysis
        self.assertEqual(analysis.processed_count, 2)
        self.assertIs(analysis.result(12).status, PositionAnalysisStatus.NO_SCORE)
        self.assertIsNone(analysis.result(12).score)
        self.assertEqual(analysis.result(12).depth, 4)
        self.assertEqual(analysis.result(12).candidates[0].pv, HISTORY[12])
        self.assertIsNone(analysis.evaluation_change(12))

    def test_unknown_legacy_origin_and_terminal_position_never_start_engine(self):
        terminal = len(MATE_HISTORY)
        for replay, selection, reason in (
            (old_replay(standard_document(side="white")), between(0, 0), "開始手数"),
            (history_replay(terminal, history=MATE_HISTORY, games_plies=terminal), between(terminal, terminal), "合法手"),
        ):
            with self.subTest(reason=reason):
                self.open(replay, selection=selection)
                self.wait_complete()
                result = self.controller.analysis.result(selection.first)
                self.assertIs(result.status, PositionAnalysisStatus.UNAVAILABLE)
                self.assertIn(reason, result.reason)
                self.assertIsNone(result.score)
                self.assertEqual(self.commands(), [])
                self.close_controller()

    def test_stop_during_preparation_prevents_late_target_from_starting_engine(self):
        entered, cancelled = Event(), Event()

        def prepare(prepared, session, ply, cancel):
            entered.set()
            if cancel.wait(3):
                cancelled.set()
            return AnalysisSession(ReplaySession(prepared, ply)), None

        with patch("source.controller.record_analysis_controller._prepare_target", prepare):
            self.open(selection=between(12, 12))
            self.assertTrue(entered.wait(3))
            self.controller.stop()
            self.wait(lambda: self.controller.state is RecordAnalysisState.PAUSED)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.commands(), [])
        self.assertIs(self.controller.analysis.result(12).status, PositionAnalysisStatus.PENDING)
        self.assertTrue(self.controller.resume())
        self.wait_complete()
        self.assertEqual(self.commands("position"), [target(12).position_command])

    def test_close_clears_results_and_reaps_active_engine_before_new_run(self):
        self.open(mode="record_stop_at_boundary", selection=between(12, 13))
        self.wait(lambda: bool(self.commands("go ")))
        self.controller.close()
        self.wait(lambda: self.controller.state is RecordAnalysisState.IDLE and not self.controller.busy)
        self.assertIsNone(self.controller.analysis)
        self.assertEqual(self.commands("go "), ["go movetime 1000"])
        self.assertEqual(self.commands("stop"), ["stop"])
        self.assertEqual(self.commands("quit"), ["quit"])
        self.open(selection=between(13, 13))
        self.wait_complete()
        self.assertEqual(self.commands("position"), [target(12).position_command, target(13).position_command])
