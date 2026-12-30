from dataclasses import FrozenInstanceError
from datetime import datetime
from functools import partial
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from source.controller.end_settings import Adjudication
from source.controller.game_controller import GameController
from source.controller.match_clock import ClockResult
from source.controller.match_controller import EndReason, GameState, MatchOutcome, MatchResult
from source.core.impasse import ImpasseDecision, ImpassePoints
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.engine.search_limits import SearchMode, SearchSettings
from source.engine.usi_parser import USIIdentity, USIParser
from source.engine.usi_parser import move_from_usi
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind as Error
from source.kifu.ki2_reader import parse_ki2
from source.kifu.ki2_writer import Ki2SavePlan, render_ki2, save_ki2
from source.kifu.model import ClockMode, ClockSampleKind, PlayerKind, RecordedEndReason, RecordState, SeatTimes
from test_impasse import contested_position
from test_ki2_reader import artificial_document, cycle_document, standard_document


TEST_ENGINE = Path(__file__).with_name("fixtures") / "usi_engine.py"
PLACEMENT_PIECES = ("K", "G", "S", "N", "L", "R")


class LiveRecordTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.controller = GameController(object(), debug_log_callback=lambda text: None)
        self.match = self.controller.match_controller
        self.addCleanup(self.clean_engines)
        self.start = datetime(2026, 12, 11, 10, 12, 20)
        self.later = datetime(2026, 12, 11, 13, 20, 30)

    def clean_engines(self):
        self.wait_until(lambda: not self.controller.drain_ai_turns())

    def wait_until(self, predicate):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.004)
        self.fail("Qt operation did not complete")

    def drop(self, piece, file):
        rank = "f" if self.match.current_side() == "black" else "a"
        return self.controller.submit_human_move(Move(None, str(file) + rank, drop_piece=piece))

    def place(self, total=12):
        for ply in range(total):
            self.assertTrue(self.drop(PLACEMENT_PIECES[ply // 2], ply // 2 + 1))

    def checkpoint(self, *, text=None, **settings):
        loaded = parse_ki2(standard_document() if text is None else text)
        position = loaded.record.initial_position.to_position()
        self.controller._request_new_game(settings, position)

    def capture(self):
        return self.controller.capture_game_record()

    def capture_error(self, kind):
        with self.assertRaises(Ki2SaveError) as caught:
            self.capture()
        self.assertIs(caught.exception.kind, kind)

    def render(self, captured):
        output = render_ki2(Ki2SavePlan(captured, Path("test.ki2")))
        loaded = parse_ki2(output.decode("cp932"))
        self.assertEqual(loaded.record, captured.record)
        self.assertEqual(loaded.facts.final_position_key, captured.position_key)
        return loaded.record

    def test_direct_start_waits_for_first_committed_placement_and_snapshots_are_immutable(self):
        self.assertIsNone(self.match.started_at)
        self.capture_error(Error.PLACEMENT_INCOMPLETE)
        with patch("source.controller.match_controller.datetime") as clock:
            clock.now.return_value = self.start.replace(microsecond=900)
            self.assertFalse(self.drop("P", 1))
            self.assertIsNone(self.match.started_at)
            self.place()
            self.assertEqual(clock.now.call_count, 1)
        zero = self.capture()
        self.assertEqual(zero.record.plies, 0)
        self.assertEqual(zero.record.started_at, self.start)
        self.assertEqual(zero.record.black.kind, PlayerKind.HUMAN)
        self.assertEqual(len(self.match.position.move_history), 12)
        self.assertTrue(self.controller.submit_human_move(Move("6e", "6d")))
        one = self.capture()
        self.assertEqual(one.record.initial_position, zero.record.initial_position)
        self.assertEqual(one.record.moves, (Move("6e", "6d"),))
        self.assertEqual(zero.record.plies, 0)
        self.render(zero)
        self.render(one)
        self.controller.undo_move()
        self.assertEqual(self.capture().record.initial_position, zero.record.initial_position)
        self.assertEqual(self.capture().record.plies, 0)
        self.controller.undo_move()
        self.capture_error(Error.PLACEMENT_INCOMPLETE)
        self.assertTrue(self.drop("B", 6))
        updated = self.capture()
        self.assertNotEqual(updated.record.initial_position, zero.record.initial_position)
        self.assertEqual(updated.record.started_at, self.start)
        self.assertEqual(self.render(one).moves, (Move("6e", "6d"),))
        with self.assertRaises(FrozenInstanceError):
            one.match_id = -1

    def test_final_placement_and_battle_timeouts_exclude_tentative_moves(self):
        settings = {"time_mode": "increment", "increment_ms": 5000, "lose_on_time": True}
        self.controller.new_game_from_settings(settings)
        self.place(11)
        seen = []
        def expire(side):
            seen.append((self.match.position.phase, len(self.match.position.move_history)))
            self.capture_error(Error.CAPTURE_BUSY)
            return ClockResult(timed_out=True, elapsed_ms=5001)
        with patch.object(self.match.match_clock, "finish_turn", side_effect=expire):
            self.assertFalse(self.drop("R", 6))
        self.assertEqual(seen, [("対局", 12)])
        self.assertIsNone(self.match.battle_start)
        self.assertEqual(len(self.match.position.move_history), 11)
        self.capture_error(Error.PLACEMENT_INCOMPLETE)

        self.controller.new_game_from_settings(settings)
        self.place()
        previous = self.capture()
        with patch.object(self.match.match_clock, "finish_turn", side_effect=expire):
            self.assertFalse(self.controller.submit_human_move(Move("6e", "6d")))
        ended = self.capture()
        self.assertEqual(ended.position_key, previous.position_key)
        self.assertEqual(ended.record.plies, 0)
        self.assertIs(ended.record.result.reason, RecordedEndReason.TIMEOUT)
        self.assertEqual(ended.record.metadata.clock_snapshot.committed.black_ms, 0)
        self.assertIsNone(ended.record.metadata.clock_snapshot.visible_side)
        self.render(ended)

    def test_clock_and_selection_snapshot_do_not_mutate_live_match(self):
        with patch("source.controller.match_clock.time.perf_counter", return_value=100):
            self.checkpoint(text=artificial_document({"2c": "P"}), time_mode="increment",
                            main_time_min=1, white_main_time_min=2, increment_ms=5000, white_increment_ms=3000,
                            lose_on_time=False, black_name="", white_name="後手例")
        player = self.controller.black_player
        player.handle_square_clicked("2c")
        player.handle_square_clicked("2b")
        self.assertIsNotNone(player._pending_promotion_moves)
        with patch("source.controller.match_clock.time.perf_counter", return_value=100.25):
            before = (self.match.state, self.match.result, self.match.match_clock.turn_started_at,
                      self.match.position.repetition_key(), tuple(self.match.position.move_history))
            snapshot = self.capture()
            self.assertEqual(before, (self.match.state, self.match.result, self.match.match_clock.turn_started_at,
                                      self.match.position.repetition_key(), tuple(self.match.position.move_history)))
        self.assertEqual(snapshot.record.black.name, "")
        self.assertEqual(snapshot.record.plies, 0)
        self.assertEqual(snapshot.record.metadata.clock_settings.main, SeatTimes(60_000, 120_000))
        self.assertEqual(snapshot.record.metadata.clock_settings.increment, SeatTimes(5_000, 3_000))
        self.assertIs(snapshot.record.metadata.clock_settings.lose_on_time, False)
        sample = snapshot.record.metadata.clock_snapshot
        self.assertEqual((sample.kind, sample.committed, sample.visible_side, sample.visible_remaining_ms),
                         (ClockSampleKind.SAVE, SeatTimes(60_000, 120_000), "black", 64_750))
        self.controller.handle_promotion_choice(True)
        self.assertEqual(self.capture().record.moves, (Move("2c", "2b", True),))
        self.assertEqual(snapshot.record.plies, 0)
        self.render(snapshot)

    def test_callbacks_cannot_capture_intermediate_mate_or_switch(self):
        self.checkpoint(text=artificial_document({"2b": "R", "3b": "G", "2c": "G"}))
        old_id = self.match.match_id
        def read_during_commit(*_args):
            self.capture_error(Error.CAPTURE_BUSY)
        original = self.match.on_game_over
        def game_over(result):
            read_during_commit(result)
            original(result)
        with (patch.object(self.match, "on_move_played", Mock(side_effect=read_during_commit)) as moved,
              patch.object(self.match, "on_game_over", Mock(side_effect=game_over)) as ended):
            self.assertTrue(self.controller.submit_human_move(Move("2b", "1b")))
        moved.assert_called_once()
        ended.assert_called_once()
        snapshot = self.capture()
        self.assertEqual(snapshot.match_id, old_id)
        self.assertIs(snapshot.record.result.reason, RecordedEndReason.CHECKMATE)
        self.assertEqual(self.render(snapshot).plies, 1)
        with patch.object(self.controller, "clear_human_selection", side_effect=read_during_commit):
            self.controller.new_game()
        self.capture_error(Error.PLACEMENT_INCOMPLETE)

    def test_explicit_start_terminal_undo_and_reend_keep_same_logical_start(self):
        with patch("source.controller.match_controller.datetime") as wall_clock:
            wall_clock.now.return_value = self.start
            self.checkpoint()
            self.assertTrue(self.controller.submit_human_move(Move("6e", "6d")))
            self.assertTrue(self.controller.resign(self.controller.human_turn_to_resign()))
            first = self.capture()
            self.assertEqual(first.record.started_at, self.start)
            wall_clock.now.return_value = self.later
            self.controller.undo_move()
            ongoing = self.capture()
            self.assertNotEqual(ongoing.match_id, first.match_id)
            self.assertEqual(ongoing.record.started_at, self.start)
            self.assertIs(ongoing.record.result.state, RecordState.IN_PROGRESS)
            self.assertTrue(self.controller.resign(self.controller.human_turn_to_resign()))
            final = self.capture()
            self.assertEqual(final.record.started_at, self.start)
            self.assertEqual(final.record.plies, 0)
            self.assertEqual(first.record.plies, 1)
            self.checkpoint()
            self.assertEqual(self.capture().record.started_at, self.later)
        self.render(first)
        self.render(final)

    def test_from_battle_position_with_history_rejects_capture_only(self):
        loaded = parse_ki2(standard_document())
        position = loaded.record.initial_position.to_position()
        self.assertTrue(position.do_move(Move("6e", "6d")))
        self.controller.new_game(position)
        self.capture_error(Error.RECORD)
        self.assertTrue(self.controller.submit_human_move(Move("1b", "1c")))
        self.capture_error(Error.RECORD)

    def test_capture_from_another_thread_is_rejected(self):
        self.checkpoint()
        errors = []
        def attempt():
            try:
                self.capture()
            except Ki2SaveError as error:
                errors.append(error.kind)
        thread = Thread(target=attempt)
        thread.start()
        thread.join()
        self.assertEqual(errors, [Error.CAPTURE_BUSY])

    def test_existing_result_variants_roundtrip_without_changing_live_result(self):
        cases = [
            (EndReason.RESIGNATION, MatchOutcome.WHITE_WIN, None, None),
            (EndReason.TIMEOUT, MatchOutcome.WHITE_WIN, None, None),
            (EndReason.ILLEGAL_MOVE, MatchOutcome.BLACK_WIN, None, None),
            (EndReason.REPETITION, MatchOutcome.DRAW, None, None),
            (EndReason.REPETITION, MatchOutcome.BLACK_WIN, Adjudication.WHITE_LOSES, None),
            (EndReason.PERPETUAL_CHECK, MatchOutcome.BLACK_WIN, None, None),
            (EndReason.MUTUAL_PERPETUAL_CHECK, MatchOutcome.NO_OUTCOME, None, None),
            (EndReason.MUTUAL_ENTRY, MatchOutcome.DRAW, Adjudication.IMPASSE,
             ImpasseDecision(15, ImpassePoints(15, 15))),
            (EndReason.MUTUAL_ENTRY, MatchOutcome.NO_OUTCOME, Adjudication.IMPASSE,
             ImpasseDecision(15, invalid_reason="not displayed")),
            (EndReason.ENGINE_ERROR, MatchOutcome.NO_OUTCOME, None, None),
            (EndReason.INTERNAL_ERROR, MatchOutcome.NO_OUTCOME, None, None),
            (EndReason.NO_LEGAL_MOVE, MatchOutcome.NO_OUTCOME, None, None),
            (EndReason.INTERRUPTED, MatchOutcome.NO_OUTCOME, None, None),
        ]
        for reason, outcome, method, points in cases:
            with self.subTest(reason=reason, adjudication=method):
                self.checkpoint(time_mode="byoyomi", byoyomi_sec=5)
                result = MatchResult(outcome, reason, detail="private detail", impasse=points, adjudication=method)
                self.match._end_game(result)
                record = self.render(self.capture())
                self.assertIs(self.match.result, result)
                self.assertEqual(record.result.reason.value, reason.value)
                self.assertIs(record.metadata.clock_settings.mode, ClockMode.BYOYOMI)
                self.assertIs(record.metadata.clock_snapshot.kind, ClockSampleKind.END)
                self.assertIsNone(record.metadata.clock_snapshot.visible_side)
                if reason is EndReason.INTERRUPTED:
                    self.assertIs(record.result.state, RecordState.INTERRUPTED)
                    self.assertIsNone(record.result.outcome)
                else:
                    self.assertIs(record.result.state, RecordState.FINISHED)
                    self.assertEqual(record.result.outcome.value, outcome.value or "no_outcome")

    def test_rematch_keeps_previous_record_and_capture_failure_does_not_stop_next_game(self):
        for capture_fails in (False, True):
            with self.subTest(capture_fails=capture_fails):
                settings = {"black_name": "元先手", "white_name": "元後手", "repetition_adjudication": Adjudication.SWAP,
                            "automatic_restart": True}
                with patch("source.controller.match_controller.datetime") as wall_clock:
                    wall_clock.now.return_value = self.start
                    self.controller._request_new_game(settings, contested_position())
                    if capture_fails:
                        self.match.battle_start = None
                    self.match._adjudicate(EndReason.REPETITION, Adjudication.SWAP)
                    request = self.controller._pending_rematch
                    wall_clock.now.return_value = self.later
                    self.wait_until(lambda: bool(self.controller.finished_matches))
                    self.controller._process_rematch(request)
                self.assertEqual(len(self.controller.finished_matches), 1)
                old = self.controller.finished_matches[0]
                self.assertIs(old.result.reason, EndReason.REPETITION)
                self.assertEqual(self.match.started_at, self.later)
                self.assertEqual(self.controller._match_settings["black_name"], "元後手")
                if capture_fails:
                    self.assertIsNone(old.captured_record)
                    self.assertIs(old.capture_error.kind, Error.RECORD)
                else:
                    self.assertEqual(old.captured_record.record.started_at, self.start)
                    self.assertEqual(old.captured_record.record.black.name, "元先手")
                    self.assertEqual(self.render(old.captured_record).result.adjudication.value, "swap")

    def test_rule_generated_repetition_and_mutual_entry_score_are_saved(self):
        sequence = tuple(move_from_usi(text) for text in ("6e5d", "5a4b", "5d6e", "4b5a"))
        self.checkpoint(text=cycle_document(0))
        for move in sequence * 3:
            self.assertTrue(self.controller.submit_human_move(move))
        repetition = self.render(self.capture())
        self.assertEqual(repetition.moves, sequence * 3)
        self.assertIs(repetition.result.reason, RecordedEndReason.REPETITION)
        self.assertEqual(repetition.result.outcome.value, "draw")

        settings = {"mutual_entry_enabled": True, "mutual_entry_plies": 1, "impasse_scoring_enabled": True,
                    "mutual_entry_adjudication": Adjudication.IMPASSE}
        self.controller._request_new_game(settings, contested_position(8))
        self.assertTrue(self.controller.submit_human_move(Move("6b", "5b")))
        mutual_entry = self.render(self.capture())
        self.assertIs(mutual_entry.result.reason, RecordedEndReason.MUTUAL_ENTRY)
        self.assertEqual(mutual_entry.result.outcome.value, "black")
        self.assertEqual(mutual_entry.result.impasse.black_points, 17)
        self.assertEqual(mutual_entry.result.impasse.white_points, 13)

    def start_engines(self, sides, *, mode="hold", **settings):
        configuration = {f"{side}_player": "AI" for side in sides}
        configuration.update({f"{side}_engine_path": sys.executable for side in sides})
        factory = partial(AIWorker, arguments=("-u", str(TEST_ENGINE), mode),
                          timeouts=EngineTimeouts(initialization_ms=2000, stop_ms=200, quit_ms=200))
        with patch("source.controller.game_controller.AIWorker", factory):
            self.checkpoint(**configuration, **settings)

    def test_real_threaded_usi_identity_attached_to_the_right_seat_while_searching(self):
        for sides in (("black",), ("black", "white")):
            with self.subTest(sides=sides):
                self.start_engines(sides, black_search_settings=SearchSettings(SearchMode.DEPTH, 7))
                self.wait_until(lambda: self.match.state is GameState.WAIT_AI)
                first_player = self.controller.black_player
                active = self.match._active_search
                snapshot = self.capture()
                self.assertIs(self.match._active_search, active)
                self.assertTrue(snapshot.record.black.engine.name.startswith("test-engine-"))
                self.assertEqual(snapshot.record.black.search, SearchSettings(SearchMode.DEPTH, 7, 3_600_000))
                if "white" in sides:
                    self.assertTrue(snapshot.record.white.engine.name.startswith("test-engine-"))
                    self.assertNotEqual(snapshot.record.white.engine.name, snapshot.record.black.engine.name)
                    self.assertEqual(snapshot.record.white.search, SearchSettings(SearchMode.DEPTH, 1))
                else:
                    self.assertIs(snapshot.record.white.kind, PlayerKind.HUMAN)
                    self.assertIsNone(snapshot.record.white.engine)
                with TemporaryDirectory() as directory:
                    plan = Ki2SavePlan(snapshot, Path(directory, "live.ki2"))
                    with patch("source.kifu.ki2_writer.NamedTemporaryFile", side_effect=PermissionError):
                        with self.assertRaises(Ki2SaveError):
                            save_ki2(plan)
                    self.assertIs(self.match._active_search, active)
                    self.assertEqual(self.capture().position_key, snapshot.position_key)
                self.render(snapshot)
                self.checkpoint()
                self.wait_until(lambda: self.match.state is GameState.WAIT_HUMAN and not self.controller._engines)
                first_player._on_identity_ready(USIIdentity("stale"))
                first_player._on_ready(0)
                self.assertIsNone(first_player.identity_for_match(self.match.match_id))
                self.assertIsNone(self.capture().record.black.engine)

    def test_preparation_failure_has_no_start_or_engine_identity(self):
        self.checkpoint(black_player="AI", black_engine_path="")
        snapshot = self.capture()
        self.assertIsNone(snapshot.record.started_at)
        self.assertIsNone(snapshot.record.black.engine)
        self.assertIs(snapshot.record.result.reason, RecordedEndReason.ENGINE_ERROR)
        self.assertFalse(self.controller._engines)
        self.render(snapshot)

    def test_usi_identity_parser_only_accepts_known_descriptive_fields(self):
        self.assertEqual(USIParser.parse_identity("name Engine 1"), ("name", "Engine 1"))
        self.assertEqual(USIParser.parse_identity("author"), ("author", ""))
        self.assertEqual(USIParser.parse_identity("version 3.0"), ("version", "3.0"))
        for value in ("author C:\\private\\engine.exe", "name \ufffd", "path engine.exe", "author /home/me"):
            self.assertIsNone(USIParser.parse_identity(value))
