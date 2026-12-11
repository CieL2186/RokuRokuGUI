"""Regression coverage for legal moves and checkmate on the 6x6 board."""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from source.controller.game_controller import HumanPlayer
from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason, MatchController, MatchOutcome
from source.core import rules
from source.core.position import Position
from source.engine.usi_parser import move_from_usi


ROOT = Path(__file__).resolve().parents[1]


def battle(board, *, side="black", black_hand=None, white_hand=None):
    position = Position()
    position.board = position.create_empty_board() | board
    position.phase = "対局"
    position.side_to_move = side
    position.hands = {"black": black_hand or {}, "white": white_hand or {}}
    return position


def match_for(position, *, ai=False):
    match = MatchController()
    match.setup_players(Mock(is_human=not ai), Mock(is_human=True))
    match.set_match_clock(MatchClock({"time_mode": "none"}))
    match.new_game(position)
    return match


def usi_moves(position):
    return {move.to_usi() for move in position.iter_legal_moves()}


class LegalMovesTest(unittest.TestCase):
    def test_placement_is_independent_from_battle_validation(self):
        position = Position()
        with patch.object(rules, "is_in_check", side_effect=AssertionError("placement check")):
            self.assertEqual(len(usi_moves(position)), 42)
            self.assertTrue(position.has_any_legal_moves())
            self.assertFalse(position.is_stalemate())
            self.assertFalse(position.is_checkmate())
            self.assertTrue(position.do_move(move_from_usi("R*1f")))
            self.assertEqual(position.get_hand_count("black", "B"), 0)
            self.assertFalse(position.is_legal_move(move_from_usi("K*1f")))
            self.assertEqual(len(usi_moves(position)), 42)

    def test_king_cannot_be_captured_but_is_attacked(self):
        position = battle({"6f": "K", "1f": "R", "1a": "k"})
        self.assertTrue(position.is_in_check("white"))
        self.assertIn("1a", rules.get_attack_squares_from(position, "1f"))
        self.assertNotIn("1f1a", usi_moves(position))
        self.assertFalse(position.do_move(move_from_usi("1f1a")))

    def test_king_escape_capture_and_interpositions(self):
        position = battle({"1f": "K", "1a": "r", "6a": "k", "2e": "G"}, black_hand={"L": 1})
        self.assertTrue(position.is_in_check())
        legal = usi_moves(position)
        self.assertTrue({"1f2f", "2e1e", "L*1e"}.issubset(legal))
        self.assertNotIn("L*2d", legal)

        position = battle({"1f": "K", "1e": "r", "6a": "k", "2e": "G"})
        self.assertTrue({"1f1e", "2e1e"}.issubset(usi_moves(position)))

    def test_promotion_choices_and_compulsory_promotion(self):
        position = battle({"1b": "K", "1a": "r", "6a": "k", "2b": "S"})
        self.assertTrue({"2b1a", "2b1a+"}.issubset(usi_moves(position)))
        position.board["2b"] = None
        position.board["1b"], position.board["2a"] = "P", "K"
        position.board["1a"] = "g"
        self.assertTrue(position.is_in_check())
        self.assertIn("1b1a+", usi_moves(position))
        self.assertNotIn("1b1a", usi_moves(position))

    def test_double_check_disallows_single_interposition(self):
        position = battle({"1f": "K", "1a": "r", "4f": "r", "6a": "k"}, black_hand={"G": 1})
        self.assertTrue(position.is_in_check())
        self.assertEqual(usi_moves(position), {"1f2e"})

    def test_nifu_dead_rank_and_unresolved_check(self):
        position = battle({"1f": "K", "6a": "k", "1a": "r", "2e": "P"},
                          black_hand={"P": 1, "N": 1})
        self.assertNotIn("P*2d", usi_moves(position))
        position.board["2e"] = "+P"
        self.assertIsNone(rules.get_drop_error_message(position, move_from_usi("P*1e"), "black"))
        self.assertFalse(position.is_legal_move(move_from_usi("N*1b")))
        self.assertFalse(position.is_legal_move(move_from_usi("P*2d")))
        position.board["1a"] = None
        self.assertIn("P*2d", usi_moves(position))
        position.board["2e"] = "bP"
        self.assertNotIn("P*2d", usi_moves(position))

        position = battle({"1e": "K", "6a": "k", "4e": "r", "2c": "P"},
                          black_hand={"P": 1})
        self.assertTrue(position.is_in_check())
        self.assertNotIn("P*2e", usi_moves(position))
        position.board["2c"] = "+P"
        self.assertIn("P*2e", usi_moves(position))

    def test_stalemate_does_not_return_a_winner_or_draw(self):
        position = battle({"1a": "k", "6f": "K", "2c": "G", "3b": "B"}, side="white")
        self.assertTrue(position.is_stalemate())
        self.assertFalse(position.is_checkmate())
        self.assertIsNone(position.get_game_result())
        match = match_for(position)
        self.assertTrue(match.is_ended())
        self.assertEqual(match.result.reason, EndReason.NO_LEGAL_MOVE)
        self.assertEqual(match.result.outcome, MatchOutcome.NO_OUTCOME)
        position.side_to_move = "black"
        self.assertTrue(position.has_any_legal_moves())
        self.assertFalse(position.has_any_legal_moves("white"))
        self.assertFalse(position.is_stalemate())
        self.assertIsNone(position.get_game_result())

    def test_play_reaches_stalemate_without_awarding_a_win_or_draw(self):
        position = battle({"1a": "k", "6f": "K", "2c": "G", "4c": "B"})
        match = match_for(position)
        match.on_game_over = Mock()
        self.assertTrue(match.submit_move(move_from_usi("4c3b")))
        self.assertTrue(position.is_stalemate())
        self.assertTrue(match.is_ended())
        self.assertEqual(match.result.reason, EndReason.NO_LEGAL_MOVE)
        self.assertEqual(match.result.side, "white")
        self.assertEqual(match.result.outcome, MatchOutcome.NO_OUTCOME)
        self.assertIsNone(match.match_clock.current_side)
        match.on_game_over.assert_called_once_with(None)

    def test_first_legal_board_reply_stops_before_trying_a_drop(self):
        position = battle({"1f": "K", "1a": "r", "6a": "k"}, black_hand={"L": 1})
        with patch.object(rules, "_is_legal_after_move", wraps=rules._is_legal_after_move) as check, patch.object(
            rules, "get_drop_error_message", side_effect=AssertionError("unnecessary drop validation")
        ):
            self.assertFalse(position.is_checkmate())
            self.assertEqual(check.call_count, 1)

    def test_accepted_and_exceptional_probes_restore_match_state(self):
        position = battle({"6f": "K", "1a": "k", "2c": "G", "3b": "B", "2a": "p"},
                          black_hand={"P": 1})
        match = match_for(position, ai=True)

        def state():
            return (deepcopy(vars(position)), match.state, match._active_search,
                    deepcopy(vars(match.match_clock)), deepcopy(match._clock_history))

        original = state()
        usi_moves(position)
        self.assertEqual(state(), original)
        for text in ("3b2a+", "P*1b"):
            with self.subTest(text=text), patch.object(rules, "is_in_check", side_effect=RuntimeError):
                with self.assertRaises(RuntimeError):
                    position.is_legal_move(move_from_usi(text))
                self.assertEqual(state(), original)

        is_in_check = rules.is_in_check

        def fail_during_reply(board, side):
            if side == "white":
                raise RuntimeError("nested probe")
            return is_in_check(board, side)

        with patch.object(rules, "is_in_check", side_effect=fail_during_reply):
            with self.assertRaisesRegex(RuntimeError, "nested"):
                position.is_legal_move(move_from_usi("P*1b"))
        self.assertEqual(state(), original)

    def test_confirmed_record_false_mate_and_real_mate(self):
        record = next((ROOT / "docs").glob("探索設定-第5段階の検証.md"))
        false_mate = record.read_text(encoding="utf-8").split("```text\n")[1].split("```")[0].split()
        real_mate = json.loads((ROOT / "stage4-results/nnue-mate-history.json").read_text(encoding="utf-8"))
        for moves, length in ((false_mate, 48), (real_mate, 44)):
            with self.subTest(length=length):
                self.assertEqual(len(moves), length)
                position = Position()
                match = match_for(position)
                for text in moves:
                    self.assertTrue(match.submit_move(move_from_usi(text)), text)
                self.assertTrue(position.is_in_check())
                if length == 48:
                    self.assertEqual(moves[-1], "L*1d")
                    self.assertEqual(usi_moves(position), {"L*1e"})
                    self.assertFalse(position.is_checkmate())
                    self.assertFalse(match.is_ended())
                    self.assertTrue(match.submit_move(move_from_usi("L*1e")))
                    self.assertFalse(position.is_in_check("black"))
                else:
                    self.assertFalse(usi_moves(position))
                    self.assertTrue(position.is_checkmate())
                    self.assertTrue(match.is_ended())
                    self.assertEqual(position.get_game_result(), "white")


class PawnDropMateTest(unittest.TestCase):
    def setUp(self):
        self.position = battle({"6f": "K", "1a": "k", "2c": "G", "3b": "B"},
                               black_hand={"P": 1})
        self.drop = move_from_usi("P*1b")

    def test_black_pawn_drop_mate_rejected_by_gui_and_ai(self):
        position = self.position
        self.assertFalse(position.is_legal_move(self.drop))
        self.assertNotIn("P*1b", usi_moves(position))
        match = match_for(position, ai=True)
        human = HumanPlayer("black", Mock())
        human.set_match_controller(match)
        self.assertNotIn("1b", human._get_legal_drop_squares("black", "P"))
        before = deepcopy(vars(position))
        self.assertFalse(match.submit_ai_move(match._active_search, self.drop))
        self.assertTrue(match.is_ended())
        self.assertEqual(match.result.reason, EndReason.ILLEGAL_MOVE)
        self.assertEqual(match.result.outcome, MatchOutcome.WHITE_WIN)
        self.assertEqual(vars(position), before)

    def test_white_pawn_drop_mate(self):
        position = battle({"6a": "k", "1f": "K", "2d": "g", "3e": "b"},
                          side="white", white_hand={"P": 1})
        self.assertFalse(position.is_legal_move(move_from_usi("P*1e")))

    def test_nonchecking_drop_and_drop_with_king_escape_are_legal(self):
        self.assertIn("P*4c", usi_moves(self.position))
        self.position.board["3b"] = None
        self.assertTrue(self.position.is_legal_move(self.drop))

    def test_king_can_capture_undefended_checking_pawn(self):
        self.position.board["2c"] = None
        self.assertTrue(self.position.do_move(self.drop))
        self.assertIn("1a1b", usi_moves(self.position))

    def test_board_piece_can_capture_with_mandatory_promotion(self):
        position = battle({"6f": "K", "1a": "k", "2c": "G", "3b": "B", "2a": "g"},
                          black_hand={"P": 1})
        self.assertTrue(position.do_move(self.drop))
        self.assertIn("2a1b", usi_moves(position))

        # White captures a checking pawn on the last two ranks with a knight.
        position = battle({"6f": "K", "2e": "k", "1d": "n"}, black_hand={"P": 1})
        self.assertTrue(position.do_move(move_from_usi("P*2f")))
        self.assertIn("1d2f+", usi_moves(position))
        self.assertNotIn("1d2f", usi_moves(position))

    def test_pinned_defender_cannot_capture_checking_pawn(self):
        self.position.board.update({"2a": "g", "4a": "R"})
        self.assertFalse(self.position.is_legal_move(self.drop))

    def test_mating_pawn_push_is_legal(self):
        self.position.board["1c"] = "P"
        self.assertTrue(self.position.do_move(move_from_usi("1c1b")))
        self.assertTrue(self.position.is_checkmate())


if __name__ == "__main__":
    unittest.main()
