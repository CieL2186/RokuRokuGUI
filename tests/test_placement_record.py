from dataclasses import FrozenInstanceError, replace
from functools import partial
from itertools import product
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QWidget

from qt_test_support import destroy_widgets, wait_for_qt
from source.controller.end_settings import Adjudication
from source.controller.game_controller import GameController
from source.controller.match_clock import ClockResult
from source.controller.match_controller import GameState
from source.core.move import Move
from source.core.position import Position
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, render_ki2
from source.kifu.live_record import CapturedGameRecord, CapturedPlacementRecord
from source.kifu.model import (
    STANDARD_PLACEMENT_ORIGIN, ClockSampleKind, GameRecord, InitialPosition, PlacementHistory,
    PlacementMove, PlacementOnlyRecord, RecordedEndReason, RecordedResult, RecordOutcome, RecordState,
)
from test_ai_move_pacing import ManualTimer


TEST_ENGINE = Path(__file__).with_name("fixtures") / "usi_engine.py"


def standard_moves(black_major="R", white_major="R"):
    moves = []
    for file, (black_piece, white_piece) in enumerate(zip("KGSNL" + black_major, "KGSNL" + white_major), 1):
        moves.extend((PlacementMove("black", black_piece, f"{file}f"),
                      PlacementMove("white", white_piece, f"{file}a")))
    return tuple(moves)


class PlacementRecordTest(unittest.TestCase):
    def test_standard_origin_and_legal_prefixes(self):
        moves = standard_moves()
        placement = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, moves)
        start = placement.to_position(plies=0)
        self.assertEqual(start.side_to_move, "black")
        self.assertEqual({sq: p for sq, p in start.board.items() if p is not None},
                         {f"{file}{rank}": piece for file in range(1, 7) for rank, piece in (("b", "p"), ("e", "P"))})
        available = {side: dict.fromkeys("KGSNLRB", 1) for side in ("black", "white")}
        self.assertEqual(start.hands, available)
        for count in range(13):
            with self.subTest(count=count):
                state = placement.to_position(plies=count)
                self.assertEqual(state.phase, "配置" if count < 12 else "対局")
                self.assertEqual(state.side_to_move, "white" if count % 2 else "black")
                for move in moves[:count]:
                    self.assertEqual(state.board[move.to_square], move.piece if move.side == "black" else move.piece.lower())
                self.assertEqual(state.get_move_history(), [move.to_move() for move in moves[:count]])
                self.assertFalse(state.undo_move())
        for count in (-1, 13, True):
            with self.assertRaises(ValueError):
                placement.to_position(plies=count)

    def test_all_major_piece_combinations_and_distinct_orders(self):
        for black_major, white_major in product("RB", repeat=2):
            with self.subTest(black=black_major, white=white_major):
                moves = standard_moves(black_major, white_major)
                original = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, moves)
                reordered = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, moves[-2:] + moves[:-2])
                self.assertNotEqual(original, reordered)
                self.assertEqual(original.to_position().repetition_key(), reordered.to_position().repetition_key())
                state = reordered.to_position(plies=1)
                self.assertEqual(state.board["6f"], black_major)
                self.assertTrue({"R", "B"}.isdisjoint(state.hands["black"]))
                self.assertLessEqual({"R", "B"}, state.hands["white"].keys())
                state = reordered.to_position(plies=2)
                self.assertEqual(state.board["6a"], white_major.lower())
                self.assertTrue({"R", "B"}.isdisjoint(state.hands["white"]))

    def test_invalid_moves_and_histories(self):
        for args in (("other", "K", "1f"), ("black", "P", "1f"), ("black", "K", "7f")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                PlacementMove(*args)
        moves = standard_moves()
        cases = {
            "white first": moves[1:2],
            "same side twice": (moves[0], moves[2]),
            "wrong rank": (PlacementMove("black", "K", "1a"),),
            "occupied square": moves[:2] + (PlacementMove("black", "G", "1f"),),
            "same piece": moves[:2] + (PlacementMove("black", "K", "2f"),),
            "both major pieces": moves[-2:] + (PlacementMove("black", "B", "1f"),),
            "too long": moves + moves[:1],
            "wrong type": (moves[0].to_move(),),
        }
        for case, invalid in cases.items():
            with self.subTest(case=case), self.assertRaises(ValueError):
                PlacementHistory(STANDARD_PLACEMENT_ORIGIN, invalid)
        with self.assertRaises(ValueError):
            PlacementHistory("future-origin")

    def test_model_boundary_and_complete_position_validation(self):
        moves = standard_moves()
        placement = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, moves)
        position = placement.to_position()
        initial = InitialPosition.from_state(position.board, position.hands, position.side_to_move)
        battle_move = Move("6e", "6d")
        old = GameRecord(initial, [battle_move])
        entire = replace(old, placement=placement)
        self.assertIsNone(old.placement)
        self.assertEqual(entire.plies, 1)
        self.assertEqual(entire.moves, (battle_move,))
        self.assertEqual(entire.initial_position, old.initial_position)
        empty = PlacementOnlyRecord(PlacementHistory(STANDARD_PLACEMENT_ORIGIN))
        self.assertEqual(empty.placement.plies, 0)
        self.assertFalse(hasattr(empty, "initial_position"))
        self.assertFalse(hasattr(empty, "moves"))
        with self.assertRaises(ValueError):
            PlacementOnlyRecord(placement)
        with self.assertRaises(ValueError):
            replace(entire, placement=PlacementHistory(STANDARD_PLACEMENT_ORIGIN, moves[:-1]))

        shifted = position.board.copy()
        shifted["1f"], shifted["2f"] = shifted["2f"], shifted["1f"]
        board_mismatch = InitialPosition.from_state(shifted, position.hands, "black")
        in_hand = position.board.copy()
        in_hand["6f"] = None
        hand_mismatch = InitialPosition.from_state(in_hand, {"black": {"R": 1}, "white": {}}, "black")
        for mismatch in (board_mismatch, hand_mismatch, replace(initial, side_to_move="white")):
            with self.subTest(mismatch=mismatch), self.assertRaisesRegex(ValueError, "一致"):
                replace(entire, initial_position=mismatch)
        with self.assertRaises(ValueError):
            replace(initial, promotion_ranks=3)

    def test_immutable_history_and_partial_result_validation(self):
        move = standard_moves()[0]
        data = [move]
        placement = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, data)
        partial_record = PlacementOnlyRecord(placement)
        data.clear()
        placement.to_position().new_game()
        self.assertEqual(partial_record.placement.moves, (move,))
        for obj, attr, value in ((move, "piece", "B"), (placement, "moves", ()), (partial_record, "placement", None)):
            with self.assertRaises(FrozenInstanceError):
                setattr(obj, attr, value)
        mate = RecordedResult(RecordState.FINISHED, RecordOutcome.BLACK_WIN, RecordedEndReason.CHECKMATE)
        with self.assertRaises(ValueError):
            replace(partial_record, result=mate)


class LivePlacementRecordTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.board = QWidget()
        self.game = GameController(self.board, debug_log_callback=lambda _text: None)
        self.match = self.game.match_controller
        self.addCleanup(self.close)

    def close(self):
        self.wait(lambda: not self.game.drain_ai_turns(preserve_unstarted=True))
        self.board.close()
        destroy_widgets(self.board)

    def wait(self, condition):
        self.assertTrue(wait_for_qt(condition, seconds=6), "Qt の処理待ちが時間切れ")

    def play(self, moves):
        for move in moves:
            self.assertTrue(self.game.submit_human_move(move.to_move()))

    def start_ai(self, mode, *, side="black", release=None, **settings):
        arguments = ("-u", str(TEST_ENGINE), mode)
        if release is not None:
            arguments += (str(release),)
        worker = partial(AIWorker, arguments=arguments,
                         timeouts=EngineTimeouts(initialization_ms=3000, stop_ms=500, quit_ms=500))
        with patch("source.controller.game_controller.AIWorker", worker):
            self.game.new_game_from_settings({f"{side}_player": "AI", f"{side}_engine_path": sys.executable, **settings})

    def test_capture_at_each_of_thirteen_boundaries(self):
        moves = standard_moves("B", "R")
        for count in range(13):
            with self.subTest(count=count):
                snapshot = self.game.capture_match_record()
                self.assertEqual(snapshot.record.placement.moves, moves[:count])
                self.assertEqual(snapshot.position_key, self.game.position.repetition_key())
                if count == 12:
                    self.assertIsInstance(snapshot, CapturedGameRecord)
                    self.assertEqual(snapshot.record.plies, 0)
                    self.assertEqual(self.match.battle_start.history_boundary, count)
                    self.assertEqual(replace(snapshot.record, placement=None), self.game.capture_game_record().record)
                    continue
                self.assertIsInstance(snapshot, CapturedPlacementRecord)
                self.assertIsInstance(snapshot.record, PlacementOnlyRecord)
                with self.assertRaises(Ki2SaveError) as old_capture:
                    self.game.capture_game_record()
                self.assertIs(old_capture.exception.kind, Ki2SaveErrorKind.PLACEMENT_INCOMPLETE)
                if count == 0:
                    self.assertIsNone(snapshot.record.started_at)
                    self.assertIs(snapshot.record.result.state, RecordState.UNKNOWN)
                    self.assertIsNone(snapshot.record.result.outcome)
                    self.assertIsNone(snapshot.record.result.reason)
                    self.game.select_hand_piece("R")
                    self.game.select_hand_piece("B")
                    self.assertEqual(self.game.capture_match_record(), snapshot)
                else:
                    self.assertIsNotNone(snapshot.record.started_at)
                    self.assertIs(snapshot.record.result.state, RecordState.IN_PROGRESS)
                self.play(moves[count:count + 1])
                self.assertEqual(snapshot.record.placement.plies, count)

    def test_undo_replaces_major_piece_and_crosses_battle_boundary(self):
        moves = standard_moves()
        self.play(moves[:11])
        old_partial = self.game.capture_match_record()
        self.game.undo_move()
        self.assertEqual(self.game.capture_match_record().record.placement.moves, moves[:10])
        self.assertLessEqual({"R", "B"}, self.game.position.hands["black"].keys())
        revised = standard_moves("B", "R")
        self.play(revised[10:])
        self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
        old_complete = self.game.capture_match_record()
        self.assertEqual(old_complete.record.moves, (Move("6e", "6d"),))
        self.game.undo_move()
        self.game.undo_move()
        self.assertIsNone(self.match.battle_start)
        self.assertEqual(self.game.capture_match_record().record.placement.moves, revised[:11])
        self.assertLessEqual({"R", "B"}, self.game.position.hands["white"].keys())
        new = standard_moves("B", "B")
        self.play(new[11:])
        final = self.game.capture_match_record().record
        self.assertNotEqual(final.initial_position, old_complete.record.initial_position)
        self.assertEqual(final.placement.moves, new)
        self.assertEqual(final.plies, 0)
        self.assertEqual(old_complete.record.placement.moves, revised)
        self.assertEqual(old_partial.record.placement.moves, moves[:11])

    def test_injected_positions_cannot_supply_placement_provenance(self):
        for prefix in (0, 4):
            with self.subTest(prefix=prefix):
                position = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, standard_moves()[:prefix]).to_position()
                self.game.new_game(position)
                self.assertIsNone(self.match.placement_origin_id)
                with self.assertRaises(Ki2SaveError) as caught:
                    self.game.capture_match_record()
                self.assertIs(caught.exception.kind, Ki2SaveErrorKind.RECORD)
                self.play(standard_moves()[prefix:])
                self.assertIsNone(self.game.capture_match_record().record.placement)
        self.game.new_game()
        self.match.position = Position()
        with self.assertRaises(Ki2SaveError):
            self.game.capture_match_record()

    def test_direct_position_mutation_is_not_a_confirmed_move(self):
        self.assertTrue(self.game.position.do_move(standard_moves()[0].to_move()))
        self.assertIsNone(self.match.placement_origin_id)
        with self.assertRaises(Ki2SaveError):
            self.game.capture_match_record()
        self.game.new_game()
        self.game.position.set_piece_at("1c", "P")
        with self.assertRaisesRegex(Ki2SaveError, "一致"):
            self.game.capture_match_record()

    def test_preparation_and_other_thread_reject_new_capture(self):
        with patch.object(self.game, "_start_engines"):
            self.game.new_game_from_settings({})
        with self.assertRaises(Ki2SaveError) as preparing:
            self.game.capture_match_record()
        self.assertIs(preparing.exception.kind, Ki2SaveErrorKind.CAPTURE_BUSY)
        self.match.complete_preparation()
        snapshot = self.game.capture_match_record()
        self.assertIs(snapshot.record.result.state, RecordState.IN_PROGRESS)
        self.assertIsNotNone(snapshot.record.started_at)

        errors = []
        def attempt():
            try:
                self.game.capture_match_record()
            except Ki2SaveError as error:
                errors.append(error.kind)
        worker = Thread(target=attempt)
        worker.start()
        worker.join()
        self.assertEqual(errors, [Ki2SaveErrorKind.CAPTURE_BUSY])

    def test_timeout_rolls_back_last_tentative_placement(self):
        self.game.new_game_from_settings({"time_mode": "increment", "increment_ms": 5000, "lose_on_time": True})
        moves = standard_moves()
        self.play(moves[:-1])

        def timeout(_side):
            self.assertEqual(self.game.position.phase, "対局")
            self.assertEqual(len(self.game.position.move_history), 12)
            with self.assertRaises(Ki2SaveError) as caught:
                self.game.capture_match_record()
            self.assertIs(caught.exception.kind, Ki2SaveErrorKind.CAPTURE_BUSY)
            return ClockResult(timed_out=True, elapsed_ms=5001)

        with patch.object(self.match.match_clock, "finish_turn", side_effect=timeout):
            self.assertFalse(self.game.submit_human_move(moves[-1].to_move()))
        snapshot = self.game.capture_match_record()
        self.assertIsInstance(snapshot, CapturedPlacementRecord)
        self.assertEqual(snapshot.record.placement.moves, moves[:-1])
        self.assertIs(snapshot.record.result.reason, RecordedEndReason.TIMEOUT)
        self.assertIs(snapshot.record.metadata.clock_snapshot.kind, ClockSampleKind.END)
        self.assertIsNone(self.match.battle_start)

    def test_ai_search_pending_pause_and_resume_capture_only_committed_moves(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        release = Path(temporary.name, "release")
        self.addCleanup(release.touch)
        timer = ManualTimer()
        now = [0.0]
        self.match._now = lambda: now[0]
        self.match._schedule_ai_move = timer.arm
        self.start_ai("gated_move", release=release, ai_move_min_ms=1000)
        self.wait(lambda: self.match.state is GameState.WAIT_AI)
        self.assertEqual(self.game.capture_match_record().record.placement.plies, 0)
        release.touch()
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
        self.assertEqual(self.game.capture_match_record().record.placement.plies, 0)
        old_callback = timer.active
        self.assertTrue(self.game.pause_match())
        paused = self.game.capture_match_record()
        self.assertIs(self.match.state, GameState.PAUSED)
        self.assertEqual(paused.record.placement.plies, 0)
        now[0] = 2.0
        old_callback()
        self.assertTrue(self.game.resume_match())
        self.assertEqual(self.game.capture_match_record().record.placement.plies, 0)
        now[0] = 3.0
        callback = timer.active
        callback()
        callback()
        self.assertEqual(self.game.capture_match_record().record.placement.moves, (PlacementMove("black", "K", "6f"),))
        self.assertEqual(paused.record.placement.plies, 0)

    def test_interruption_discards_pending_ai_move(self):
        timer = ManualTimer()
        self.match._now = lambda: 0.0
        self.match._schedule_ai_move = timer.arm
        self.start_ai("normal", ai_move_min_ms=1000)
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
        callback = timer.active
        self.game.interrupt_match()
        callback()
        snapshot = self.game.capture_match_record()
        self.assertEqual(snapshot.record.placement.plies, 0)
        self.assertIs(snapshot.record.result.state, RecordState.INTERRUPTED)
        self.assertIs(snapshot.record.result.reason, RecordedEndReason.INTERRUPTED)

    def test_pausing_search_excludes_old_bestmove(self):
        received = []
        self.game._debug_log_callback = received.append
        self.start_ai("hold")
        # The fake engine enters its stop/restart scenario only after it receives go.
        self.wait(lambda: self.match.state is GameState.WAIT_AI
                  and any(line.startswith("[black] < info string searching ") for line in received))
        self.assertTrue(self.game.pause_match())
        self.assertIs(self.match.state, GameState.PAUSING)
        self.assertEqual(self.game.capture_match_record().record.placement.plies, 0)
        self.wait(lambda: self.match.state is GameState.PAUSED)
        self.assertEqual(self.game.capture_match_record().record.placement.plies, 0)
        self.assertTrue(self.game.resume_match())
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertEqual(self.game.capture_match_record().record.placement.moves, (PlacementMove("black", "K", "6f"),))

    def test_ai_final_placement_creates_complete_record_only_on_commit(self):
        timer = ManualTimer()
        now = [0.0]
        self.match._now = lambda: now[0]
        self.match._schedule_ai_move = timer.arm
        self.start_ai("gui", side="white", ai_move_min_ms=1000)
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        for black_move in standard_moves()[::2]:
            self.play((black_move,))
            self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
            pending = self.game.capture_match_record()
            self.assertIsInstance(pending, CapturedPlacementRecord)
            self.assertIsNone(self.match.battle_start)
            now[0] += 1.0
            timer.active()
        self.assertEqual(pending.record.placement.plies, 11)
        complete = self.game.capture_match_record()
        self.assertIsInstance(complete, CapturedGameRecord)
        self.assertEqual(complete.record.placement.moves[:-1], pending.record.placement.moves)
        self.assertEqual(complete.record.placement.moves[-1], PlacementMove("white", "R", "1a"))
        self.assertEqual(complete.record.plies, 0)

    def test_engine_failure_and_resignation_keep_confirmed_placement(self):
        move = standard_moves()[0]
        self.start_ai("crash", side="white", white_name="後手AI")
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.play((move,))
        self.wait(self.match.is_ended)
        failure = self.game.capture_match_record()
        self.assertEqual(failure.record.placement.moves, (move,))
        self.assertEqual(failure.record.white.name, "後手AI")
        self.assertIs(failure.record.result.reason, RecordedEndReason.ENGINE_ERROR)
        self.game.new_game_from_settings({"black_name": "新局先手"})
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertEqual(self.game.capture_match_record().record.placement.plies, 0)
        self.play((move,))
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        resignation = self.game.capture_match_record()
        self.assertNotEqual(resignation.match_id, failure.match_id)
        self.assertEqual(resignation.record.placement.moves, (move,))
        self.assertIs(resignation.record.result.reason, RecordedEndReason.RESIGNATION)
        self.assertIs(resignation.record.result.outcome, RecordOutcome.BLACK_WIN)
        self.assertEqual(failure.record.white.name, "後手AI")

    def test_real_repetition_keeps_full_archive_across_seat_swap(self):
        events = []
        self.game._on_autosave = events.append
        self.game.new_game_from_settings({
            "black_name": "元先手", "white_name": "元後手", "repetition_adjudication": Adjudication.SWAP,
            "automatic_restart": True, "autosave": AutosaveSettings(enabled=True),
        })
        placement = standard_moves()
        self.play(placement)
        opening = (Move("6e", "6d"), Move("6b", "6c"))
        cycle = (Move("6f", "6e"), Move("6a", "6b"), Move("6e", "6f"), Move("6b", "6a"))
        for move in opening + cycle * 3:
            self.assertTrue(self.game.submit_human_move(move), move)
        self.wait(lambda: bool(self.game.finished_matches))
        saved = self.game.finished_matches[0].captured_record
        self.assertEqual(saved.record.placement.moves, placement)
        self.assertEqual(saved.record.moves, opening + cycle * 3)
        self.assertIs(saved.record.result.reason, RecordedEndReason.REPETITION)
        self.assertEqual((saved.record.black.name, saved.record.white.name), ("元先手", "元後手"))
        current = self.game.capture_match_record()
        self.assertEqual((current.record.black.name, current.record.white.name), ("元後手", "元先手"))
        self.assertEqual(current.record.placement.plies, 0)
        self.assertNotEqual(current.match_id, saved.match_id)
        self.assertEqual(len(events), 1)
        self.assertIs(saved, events[0].captured)

    def test_legacy_save_plan_refuses_to_drop_new_placement_information(self):
        self.play(standard_moves())
        captured = self.game.capture_match_record()
        path = Path("placement.ki2")
        basic = Ki2SavePlan(captured, path, Ki2OutputFormat.BASIC)
        with self.assertRaises(Ki2SaveError) as caught:
            render_ki2(basic)
        self.assertIs(caught.exception.kind, Ki2SaveErrorKind.OMISSIONS_UNAPPROVED)
        self.assertIn(b"v=2 scope=annotations", render_ki2(Ki2SavePlan(captured, path)))
        self.assertIn(b"v=1 scope=annotations", render_ki2(Ki2SavePlan(self.game.capture_game_record(), path)))
