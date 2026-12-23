from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, wait_for_qt
from source.controller.end_settings import Adjudication
from source.controller.match_controller import EndReason, GameState, SearchRequest
from source.controller.match_search_info import MAX_EVALUATION_POINTS, MatchSearchInfo, SearchStatus
from source.controller.rematch import RematchRequest
from source.core.position import Position
from source.engine.ai_worker import AIWorker
from source.engine.search_info import (
    CentipawnScore, CompleteInfoBuffer, MateScore, SearchContext, SearchEngine, SearchInfoAccumulator,
    SearchPosition, SearchUpdate,
)
from source.engine.usi_parser import MAX_SEARCH_CANDIDATES, ScoreBound, USIIdentity, USIParser, move_from_usi
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from test_ai_move_pacing import ManualTimer
from test_analysis_controller import ENABLE_WDL
from test_engine_communication import PYTHON


FIXTURE = Path(__file__).parent / "fixtures" / "search_info_engine.py"


class EvaluationHistoryTest(unittest.TestCase):
    def test_complete_rows_coalesce_in_receive_order_and_partial_rows_require_a_drain(self):
        buffer = CompleteInfoBuffer()
        first = "depth 1 score cp 1 multipv 1 nodes 4 pv N*1f"
        second = "depth 1 score cp 2 multipv 2 nodes 5 pv K*1f"
        latest = "depth 2 score cp 3 multipv 1 nodes 7 pv N*1f"
        for row in (first, second, latest):
            self.assertTrue(buffer.offer(row))
        self.assertFalse(buffer.offer("depth 3 score cp 4 multipv 1"))
        self.assertFalse(buffer.offer("depth 3 score cp 4 nodes 9 time 4 pv N*1f"))
        self.assertEqual(buffer.take(), (second, latest))
        self.assertFalse(buffer.offer("depth 4 score cp 5 nodes 11 pv N*1f multipv 2"))
        self.assertTrue(buffer.offer("depth 4 score mate -0 nodes 11 time 4 pv resign"))
        self.assertEqual(len(buffer.take()), 1)

    def test_complete_wdl_rows_coalesce_with_later_rows_that_omit_wdl(self):
        buffer = CompleteInfoBuffer()
        wdl = "rrwdl v1 calibrated.1 placement 650 120 230"
        for depth in range(8000):
            rank = depth % MAX_SEARCH_CANDIDATES + 1
            self.assertTrue(buffer.offer(f"depth {depth} score cp 1 multipv {rank} nodes 2 {wdl} pv N*1f"))
        latest = "depth 8000 score cp 2 multipv 1 nodes 3 pv K*1f"
        self.assertTrue(buffer.offer(latest))
        batch = buffer.take()
        self.assertEqual(len(batch), MAX_SEARCH_CANDIDATES)
        self.assertEqual(batch[-1], latest)
        self.assertEqual([USIParser.parse_info(row).rank for row in batch], [*range(2, 9), 1])
        self.assertTrue(all(USIParser.parse_info(row).wdl is not None for row in batch[:-1]))
        self.assertIsNone(USIParser.parse_info(latest).wdl)

    def test_bounded_points_and_truncation_after_successful_undo(self):
        with redirect_stdout(StringIO()):
            position = SearchPosition.capture(Position(keep_undo=False))
        engine = SearchEngine(1, USIIdentity())
        store = MatchSearchInfo()
        store.reset(1)
        reply = USIParser.parse_bestmove("N*1f")
        info = USIParser.parse_info("depth 1 score cp 75 pv N*1f")
        for index in range(MAX_EVALUATION_POINTS + 3):
            context = SearchContext(index + 1, engine, position, index, match_id=1, turn_id=index + 1)
            mailbox = store.begin(context)
            accumulator = SearchInfoAccumulator(context)
            accumulator.update(info)
            mailbox.publish(SearchUpdate(accumulator.snapshot(), reply))
            store.commit(SearchRequest(1, index + 1, "black"), reply.move, index + 1)

        before = store.history()
        self.assertEqual(len(before.points), MAX_EVALUATION_POINTS)
        self.assertEqual((before.points[0].ply, before.evicted_through_ply), (4, 3))
        store.undo(2, 5)
        self.assertEqual([point.ply for point in store.history().points], [4, 5])
        self.assertEqual(store.history().match_id, 2)
        self.assertEqual(before.points[-1].ply, MAX_EVALUATION_POINTS + 3)
        store.undo(2, 2)
        self.assertEqual(store.history().points, ())
        self.assertEqual(store.history().evicted_through_ply, 2)
        store.reset(3)
        self.assertEqual(store.history().evicted_through_ply, 0)


class MatchSearchInfoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory(prefix="roku-search-info-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.release = self.root / "release"
        self.window = MainWindow(kifu_settings=QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat))
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.debug = self.window.debug_window
        self.modes = {}
        self.players = []
        self.info_signals = []
        factory = patch("source.controller.game_controller.AIWorker", self.worker)
        factory.start()
        self.addCleanup(factory.stop)
        self.addCleanup(self.close)
        self.window.show()

    def worker(self, side, **kwargs):
        self.players.append(self.game.black_player if side == "black" else self.game.white_player)
        mode = self.modes[side]
        arguments = ("-u", str(FIXTURE), mode, str(self.release))
        if mode.startswith("wdl"):
            arguments += (str(self.root / f"usi-{side}.txt"),)
        worker = AIWorker(side, **kwargs, arguments=arguments)
        worker.info.connect(lambda *args: self.info_signals.append(args), Qt.ConnectionType.DirectConnection)
        return worker

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=8), "Qt processing deadline expired")

    def close(self):
        self.release.touch()
        self.window.close()
        self.wait(lambda: not self.window.isVisible() and not self.game._engines and not self.window.file_actions.saves.busy)
        self.assertIsNone(self.match._pending_ai_move)
        self.assertIsNone(self.match._cancel_ai_move_timer)
        self.assertFalse(self.window.clock_timer.isActive())
        for player in self.players:
            self.assertIsNone(player._thread)
            self.assertIsNone(player._worker)
        destroy_widgets(self.window, self.debug)

    def start(self, black=None, white=None, **settings):
        self.modes = {"black": black, "white": white}
        self.game.new_game_from_settings({
            "black_player": "AI" if black else "Human", "white_player": "AI" if white else "Human",
            "black_engine_path": PYTHON, "white_engine_path": PYTHON, "show_game_result": False,
            **settings,
        })

    def current(self):
        status = self.game.search_info_snapshot()
        return status.black.current or status.white.current

    def test_short_searches_record_both_phases_and_save_committed_game(self):
        self.start("play", "play", autosave=AutosaveSettings(True, self.root))
        self.wait(lambda: self.match.is_ended() and not self.game._engines and not self.window.file_actions.saves.busy)
        history = self.game.evaluation_history()
        points = history.points
        self.assertEqual(len(points), 44)
        self.assertEqual([point.ply for point in points], list(range(1, 45)))
        self.assertEqual([(point.context.position.phase, point.context.phase_ply) for point in points[11:13]],
                         [("配置", 12), ("対局", 1)])
        self.assertEqual(points[0].black_score, CentipawnScore(120, ScoreBound.EXACT))
        self.assertEqual(points[1].black_score, CentipawnScore(-121, ScoreBound.UPPER))
        self.assertEqual(points[41].black_score, MateScore("white", 3, ScoreBound.EXACT))
        self.assertEqual(points[42].black_score, MateScore("white", 2, ScoreBound.EXACT))
        self.assertEqual([point.move for point in points], self.match.position.move_history)
        self.assertEqual(len({point.context.engine.generation for point in points}), 2)
        self.assertEqual(len({point.context.match_id for point in points}), 1)
        self.assertEqual(len({point.context.search_id for point in points}), 44)
        self.assertEqual(len({point.context.turn_id for point in points}), 44)
        self.assertEqual([point.context.position.previous_move for point in points[1:]],
                         [point.move for point in points[:-1]])
        self.assertEqual(self.game.search_info_snapshot().end_reason, EndReason.CHECKMATE.value)
        self.assertEqual(self.info_signals, [])
        saved, = self.root.glob("*.ki2")
        self.assertEqual(load_ki2(saved).record.moves, tuple(self.match.position.move_history[12:]))

    def test_partial_info_and_missing_fields_do_not_block_legal_moves(self):
        self.start("partial", "partial")
        self.wait(lambda: self.match.is_ended())
        point, = self.game.evaluation_history().points
        self.assertEqual((point.ply, point.black_score.value, point.depth), (2, -45, 4))
        self.assertEqual(len(self.match.position.move_history), 44)
        final = self.game.search_info_snapshot().black.previous.update.snapshot
        self.assertEqual(final.progress.nodes, 112)
        self.assertIsNone(final.candidates[0].latest_score)
        self.assertIsNotNone(final.candidates[0].latest_pv)

    def test_flood_and_debug_controls_do_not_change_search_results(self):
        legacy = []
        self.game._debug_log_callback = legacy.append
        for recording in (True, False):
            with self.subTest(recording=recording):
                self.debug.set_recording(recording)
                self.debug.clear()
                legacy.clear()
                self.debug._set_retained_rows(1000)
                old = self.match.match_id
                self.start("flood")
                self.wait(lambda: self.match.match_id != old and self.match.state is GameState.WAIT_HUMAN)
                result = self.game.search_info_snapshot().black.previous
                self.debug.clear()
                self.assertEqual(self.game.search_info_snapshot().black.previous, result)
                snapshot = result.update.snapshot
                self.assertEqual(len(snapshot.candidates), MAX_SEARCH_CANDIDATES)
                self.assertEqual(snapshot.candidates[-1].latest_score.info.score.token, "7999")
                self.assertEqual(snapshot.candidates[0].latest_score.black_score.value, 120)
                self.assertEqual(self.game.evaluation_history().points[0].black_score.value, 120)
                self.assertEqual(self.info_signals, [])
                self.assertEqual(sum(line.startswith("[black] < info ") for line in legacy), 1)

    def test_live_wdl_negotiation_flood_limits_and_undo(self):
        self.start(white="wdl_flood")
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertTrue(self.game.submit_human_move(move_from_usi("N*1f")))
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN and len(self.match.position.move_history) == 2)
        before = self.game.search_info_snapshot().white.previous.update.snapshot
        commands = (self.root / "usi-white.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(commands[:4], ["usi", ENABLE_WDL, "isready", "usinewgame"])
        self.assertEqual(len(before.candidates), MAX_SEARCH_CANDIDATES)
        first, second, *_, last = before.candidates
        self.assertEqual((first.latest_wdl.black_wdl.win, first.latest_wdl.black_wdl.draw,
                          first.latest_wdl.black_wdl.loss), (230, 120, 650))
        self.assertEqual((before.context.confirmed_plies, before.context.position.side_to_move), (1, "white"))
        self.assertEqual(first.latest_score.black_score.value, -121)
        self.assertIs(first.latest_wdl, first.latest_pair)
        self.assertIsNone(second.latest_wdl)
        self.assertEqual(last.latest_wdl.info.score.token, "7999")
        self.assertEqual(self.game.evaluation_history().points[0].black_score.value, -121)
        self.assertEqual(self.info_signals, [])

        self.game.undo_move()
        self.assertIsNone(self.game.search_info_snapshot().white.previous)
        self.assertEqual(self.match.position.move_history, [])
        self.assertTrue(self.game.submit_human_move(move_from_usi("N*1f")))
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN and len(self.match.position.move_history) == 2)
        after = self.game.search_info_snapshot().white.previous.update.snapshot
        self.assertGreater(after.context.search_id, before.context.search_id)
        self.assertGreater(after.context.undo_generation, before.context.undo_generation)
        self.assertEqual(after.context.engine, before.context.engine)
        self.assertEqual(after.candidates[0].latest_wdl.black_wdl, first.latest_wdl.black_wdl)
        old_match = self.match.match_id
        self.start()
        self.wait(lambda: self.match.match_id != old_match and self.match.state is GameState.WAIT_HUMAN)
        self.assertIsNone(self.game.search_info_snapshot().white.previous)

    def test_live_wdl_isolated_between_paused_and_restarted_searches(self):
        opened = []
        original = self.match.open_search_info

        def capture(*args):
            mailbox = original(*args)
            opened.append(mailbox)
            return mailbox

        with patch.object(self.match, "open_search_info", side_effect=capture):
            self.start("wdl_pause")
            self.wait(lambda: self.current() is not None and self.current().update.snapshot.candidates)
            before = self.current().update.snapshot
            self.assertEqual(before.candidates[0].latest_wdl.black_wdl.model_id, "calibrated.1")
            self.assertTrue(self.game.pause_match())
            self.wait(lambda: self.match.state is GameState.PAUSED)
            self.assertIs(self.current().update.snapshot, before)
            self.assertTrue(self.game.resume_match())
            next_search = self.current().update.snapshot
            self.assertNotEqual(next_search.context.search_id, before.context.search_id)
            self.assertEqual(next_search.context.position, before.context.position)
            opened[1].publish(SearchUpdate(before))
            self.assertEqual(opened[1].read().snapshot.candidates, ())
            self.release.touch()
            self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
            after = self.game.search_info_snapshot().black.previous.update.snapshot
            self.assertEqual(after.context, next_search.context)
            self.assertIsNone(after.candidates[0].latest_wdl)
            self.assertEqual(after.candidates[0].latest_score.black_score.value, 222)
            self.assertIs(opened[0].read().snapshot, before)

    def test_mismatching_pv_and_bestmove_are_retained_without_a_graph_point(self):
        self.start("mismatch")
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        result = self.game.search_info_snapshot().black.previous
        self.assertEqual(result.update.reply.move.to_usi(), "N*1f")
        self.assertEqual(result.update.snapshot.candidates[0].latest_pair.info.pv, ("K*1f",))
        self.assertEqual(self.game.evaluation_history().points, ())

    def test_pause_revokes_mailbox_and_restarts_with_an_empty_new_search(self):
        opened = []
        original = self.match.open_search_info

        def capture(*args):
            mailbox = original(*args)
            opened.append(mailbox)
            return mailbox

        with patch.object(self.match, "open_search_info", side_effect=capture):
            self.start("pause")
            self.wait(lambda: self.current() is not None and self.current().update.snapshot.candidates)
            before = self.current().update.snapshot
            self.assertTrue(self.game.pause_match())
            self.assertIs(self.current().status, SearchStatus.STOPPING)
            self.wait(lambda: self.match.state is GameState.PAUSED)
            self.assertEqual(self.current().update.snapshot, before)
            self.assertIs(self.current().status, SearchStatus.CANCELLED)
            self.assertIsNone(self.game.search_info_snapshot().black.previous)
            self.assertTrue(self.game.resume_match())
            after = self.current().update.snapshot
            self.assertEqual(after.candidates, ())
            self.assertNotEqual(after.context.search_id, before.context.search_id)
            self.assertEqual(after.context.turn_id, before.context.turn_id)
            self.assertEqual(after.context.position, before.context.position)
            opened[1].publish(SearchUpdate(before))
            opened[0].publish(SearchUpdate(replace(before, candidates=())))
            self.assertEqual(self.current().update.snapshot, after)
            self.assertEqual(opened[0].read().snapshot, before)
            self.release.touch()
            self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        point, = self.game.evaluation_history().points
        self.assertEqual((point.context.search_id, point.black_score.value), (after.context.search_id, 222))

    def test_waiting_pausing_and_failed_undo_do_not_duplicate_points_or_consume_clock(self):
        now = 0.0
        timer = ManualTimer()
        self.match._now = lambda: now
        self.match._schedule_ai_move = timer.arm
        self.start("play", ai_move_min_ms=1000, time_mode="byoyomi", byoyomi_ms=500, lose_on_time=True)
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
        pending = self.current().update
        stale = timer.active
        self.assertIs(self.current().status, SearchStatus.MOVE_PENDING)
        self.assertFalse(self.match.undo_move())
        self.assertEqual(self.game.evaluation_history().points, ())
        now = 0.2
        self.assertTrue(self.game.pause_match())
        self.assertEqual((self.current().status, self.current().update), (SearchStatus.MOVE_PAUSED, pending))
        stale()
        now = 5.0
        self.assertTrue(self.game.resume_match())
        self.assertIs(self.current().status, SearchStatus.MOVE_PENDING)
        self.assertEqual(self.current().update, pending)
        now = 6.0
        due = timer.active
        due()
        due()
        self.assertEqual(len(self.game.evaluation_history().points), 1)
        self.assertEqual(self.match.state, GameState.WAIT_HUMAN)
        self.assertIsNone(self.match.result)

    def test_undo_after_end_then_side_swap_keeps_only_current_game_history(self):
        self.start("play", "play", black_name="A", white_name="B")
        self.wait(lambda: self.match.is_ended() and not self.game._engines)
        old_history = self.game.evaluation_history()
        old_id = self.match.match_id
        self.assertEqual(self.match.undo_moves(2, defer_start=True), 2)
        self.assertNotEqual(self.match.match_id, old_id)
        self.assertEqual(self.game.evaluation_history().points, old_history.points[:-2])
        self.assertIsNone(self.game.search_info_snapshot().black.previous)
        self.assertIsNone(self.game.search_info_snapshot().white.previous)
        self.game.interrupt_match()
        request = RematchRequest(self.game._series_id, self.match.match_id, Adjudication.SWAP)
        self.game._start_rematch(request)
        self.wait(lambda: self.match.is_ended() and not self.game._engines)
        new_history = self.game.evaluation_history()
        self.assertNotEqual(new_history.match_id, old_history.match_id)
        self.assertEqual(len(new_history.points), 44)
        self.assertEqual((self.game._match_settings["black_name"], self.game._match_settings["white_name"]), ("B", "A"))
        self.assertGreater(new_history.points[0].context.engine.generation,
                           old_history.points[-1].context.engine.generation)
        self.start()
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertEqual(self.game.evaluation_history().points, ())

    def test_human_move_has_no_evaluation_and_live_undo_clears_reverted_point(self):
        self.start(white="play")
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertTrue(self.game.submit_human_move(move_from_usi("N*1f")))
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        point, = self.game.evaluation_history().points
        self.assertEqual((point.ply, point.context.position.side_to_move), (2, "white"))
        self.game.undo_move()
        self.assertEqual(self.match.position.move_history, [])
        self.assertEqual(self.game.evaluation_history().points, ())
        self.assertIsNone(self.game.search_info_snapshot().white.previous)
        self.assertTrue(self.game.submit_human_move(move_from_usi("N*1f")))
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        reapplied, = self.game.evaluation_history().points
        self.assertGreater(reapplied.context.undo_generation, point.context.undo_generation)
        self.assertEqual(reapplied.ply, point.ply)

    def test_engine_failure_and_clock_timeout_leave_no_uncommitted_point(self):
        self.start("crash")
        self.wait(lambda: self.current() is not None and self.current().update.snapshot.candidates)
        self.release.touch()
        self.wait(lambda: self.match.is_ended() and not self.game._engines)
        self.assertEqual(self.game.search_info_snapshot().end_reason, EndReason.ENGINE_ERROR.value)
        self.assertIs(self.current().status, SearchStatus.ENDED)
        self.assertEqual(self.current().update.snapshot.candidates[0].latest_score.black_score.value, 51)
        self.assertEqual(self.game.evaluation_history().points, ())

        self.release.unlink()
        self.start("gated", time_mode="byoyomi", byoyomi_ms=150, lose_on_time=True)
        self.wait(lambda: self.match.is_ended())
        self.assertEqual(self.game.search_info_snapshot().end_reason, EndReason.TIMEOUT.value)
        self.assertEqual(self.game.evaluation_history().points, ())
