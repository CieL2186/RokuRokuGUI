from dataclasses import replace
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QMessageBox

from qt_test_support import destroy_main_window
from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason, MatchController, MatchOutcome
from source.core.position import Position
from source.engine.usi_parser import BestMoveKind, USIParser, move_from_usi
from source.gui.main_window import MainWindow


class MatchEndTest(unittest.TestCase):
    def make_match(self, ai=False):
        match = MatchController()
        match.setup_players(Mock(is_human=not ai), Mock(is_human=True))
        match.set_match_clock(MatchClock({
            "time_mode": "increment", "black_increment_ms": 100, "lose_on_time": True,
        }))
        match.new_game()
        return match

    def test_bestmove_classification(self):
        for text, kind in {
            "4f4e ponder 3a3b": BestMoveKind.MOVE, "K*6f": BestMoveKind.MOVE,
            "resign": BestMoveKind.RESIGN, "win": BestMoveKind.WIN,
            "": BestMoveKind.INVALID, "1g1f": BestMoveKind.INVALID,
            "resign extra": BestMoveKind.INVALID, "4f4e ponder": BestMoveKind.INVALID,
        }.items():
            with self.subTest(text=text):
                self.assertEqual(USIParser.parse_bestmove(text).kind, kind)

    def test_gui_clock_resignation_boundary_and_frozen_clock_history(self):
        for ai in (False, True):
            for elapsed in (99, 100, 101):
                with self.subTest(ai=ai, elapsed=elapsed):
                    match = self.make_match(ai)
                    before = match.match_clock.snapshot_remaining()
                    submit, token = ((match.submit_ai_resignation, match._active_search) if ai else
                                     (match.submit_human_resignation, match.human_turn()))
                    notified = []
                    match.on_game_over = lambda value: notified.append((value, match.result))
                    with patch.object(match.match_clock, "elapsed_ms", return_value=elapsed):
                        self.assertEqual(submit(token), elapsed <= 100)
                    self.assertEqual(match.result.outcome, MatchOutcome.WHITE_WIN)
                    self.assertEqual(match.result.reason, EndReason.RESIGNATION if elapsed <= 100 else EndReason.TIMEOUT)
                    self.assertEqual(match.match_clock.snapshot_remaining(), before)
                    self.assertIsNone(match.match_clock.current_side)
                    self.assertEqual(match._clock_history, [])
                    self.assertEqual(match.position.get_move_history(), [])
                    self.assertEqual(notified, [("white", match.result)])
                    self.assertFalse(submit(token))
                    self.assertEqual(len(notified), 1)

    def test_old_request_and_internal_error(self):
        match = self.make_match(ai=True)
        old = match._active_search
        match.new_game()
        current = match._active_search
        for wrong in (old, replace(current, search_id=-1), replace(current, side="white")):
            self.assertFalse(match.submit_ai_resignation(wrong))
        with patch.object(match.position, "is_legal_move", side_effect=RuntimeError("validation")):
            self.assertFalse(match.submit_ai_move(current, move_from_usi("K*6f")))
        self.assertEqual(match.result.reason, EndReason.INTERNAL_ERROR)
        self.assertEqual(match.result.outcome, MatchOutcome.NO_OUTCOME)
        self.assertEqual(match.position.get_move_history(), [])
        self.assertFalse(match.submit_ai_resignation(current))

    def test_resignation_in_battle_with_legal_moves(self):
        match = self.make_match(ai=True)
        position = Position()
        position.board = position.create_empty_board() | {"6f": "K", "1a": "k"}
        position.hands = {"black": {}, "white": {}}
        position.phase = "対局"
        match.new_game(position)
        board, hands = position.get_board(), position.get_hands()
        self.assertTrue(match.submit_ai_resignation(match._active_search))
        self.assertEqual(match.result.reason, EndReason.RESIGNATION)
        self.assertEqual(position.get_board(), board)
        self.assertEqual(position.get_hands(), hands)
        self.assertEqual(position.get_move_history(), [])

    def test_already_mated_position_does_not_start_an_ai_search(self):
        match = self.make_match(ai=True)
        mate_history = Path(__file__).resolve().parents[1] / "stage4-results/nnue-mate-history.json"
        position = Position()
        for text in json.loads(mate_history.read_text(encoding="utf-8")):
            self.assertTrue(position.do_move(move_from_usi(text)))
        match.black_player.start_turn.reset_mock()
        match.new_game(position)
        self.assertEqual(match.result.reason, EndReason.CHECKMATE)
        match.black_player.start_turn.assert_not_called()
        self.assertIsNone(match.match_clock.current_side)

    def test_illegal_move_after_clock_expiry_loses_on_time(self):
        match = self.make_match(ai=True)
        with patch.object(match.match_clock, "elapsed_ms", side_effect=[90, 101]):
            self.assertFalse(match.submit_ai_move(match._active_search, move_from_usi("P*6f")))
        self.assertEqual(match.result.reason, EndReason.TIMEOUT)
        self.assertEqual(match.position.get_move_history(), [])

    def test_confirmation_token_invalidated_after_undo_and_replay(self):
        match = self.make_match()
        with patch.object(match.match_clock, "elapsed_ms", return_value=0):
            move = move_from_usi("K*6f")
            self.assertTrue(match.submit_move(move))
            token = match.human_turn()
            self.assertTrue(match.undo_move())
            self.assertTrue(match.submit_move(move))
            current = match.human_turn()
            self.assertEqual((current.match_id, current.side), (token.match_id, token.side))
            self.assertNotEqual(current.turn_id, token.turn_id)
            self.assertFalse(match.submit_human_resignation(token))
            self.assertTrue(match.submit_human_resignation(current))
        self.assertTrue(match.undo_move())
        self.assertIsNone(match.result)

    def test_stale_confirmation_cannot_apply_after_interrupt_or_new_game(self):
        match = self.make_match()
        token = match.human_turn()
        match.interrupt("interrupted")
        result = match.result
        self.assertFalse(match.submit_human_resignation(token))
        self.assertIs(match.result, result)
        self.assertFalse(match.undo_move())
        self.assertIs(match.result, result)
        match.new_game()
        self.assertFalse(match.submit_human_resignation(token))


class HumanResignGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.addCleanup(destroy_main_window, self.window)
        self.addCleanup(self.window.close)
        self.window.controller.new_game_from_settings({"time_mode": "none"})
        self.match = self.window.controller.match_controller

    def test_confirmation_cancel_accept_and_undo(self):
        self.assertTrue(self.window.resign_action.isEnabled())
        self.assertTrue(self.match.submit_move(move_from_usi("K*6f")))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel) as dialog:
            self.window.resign_action.trigger()
            self.assertIn("後手", dialog.call_args.args[2])
            self.assertEqual(dialog.call_args.args[-1], QMessageBox.StandardButton.Cancel)
        self.assertIsNone(self.match.result)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.window.resign_action.trigger()
        self.assertEqual(self.match.result.reason, EndReason.RESIGNATION)
        self.assertEqual(self.match.result.side, "white")
        self.assertFalse(self.window.resign_action.isEnabled())
        self.assertEqual(len(self.match.position.get_move_history()), 1)
        self.window.undo_button.click()
        self.assertIsNone(self.match.result)
        self.assertTrue(self.window.resign_action.isEnabled())
        self.assertEqual(len(self.match.position.get_move_history()), 0)

    def test_timeout_while_confirmation_is_open(self):
        clock = MatchClock({"time_mode": "byoyomi", "black_byoyomi_ms": 100, "lose_on_time": True})
        self.match.set_match_clock(clock)
        clock.start_turn("black")

        def confirm(*args):
            with patch.object(clock, "elapsed_ms", return_value=101):
                self.assertTrue(self.match.check_timeout())
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "question", side_effect=confirm):
            self.window.resign_action.trigger()
        self.assertEqual(self.match.result.reason, EndReason.TIMEOUT)
