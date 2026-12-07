from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from source.controller.end_settings import EndSettings
from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason, MatchOutcome
from source.controller.repetition_history import RepetitionEntry
from source.core.impasse import (
    ImpassePoints, InvalidImpassePosition, adjudicate_impasse, is_mutual_entry, score_impasse,
)
from source.core.position import Position
from source.engine.usi_parser import move_from_usi

from test_repetition import new_match, play, position_for


ROOT = Path(__file__).resolve().parents[1]
RECORD = json.loads((ROOT / "stage4-results/nnue-mate-history.json").read_text(encoding="utf-8"))


def begin(position, **settings):
    match = new_match()
    match.new_game(position, end_settings=EndSettings(**settings))
    return match


def contested_position(black_pawns=6):
    position = position_for({"6b": "K", "1e": "k"})
    position.hands = {
        "black": {"R": 1, "P": black_pawns, "G": 1, "S": 1, "N": 1, "L": 1},
        "white": {"B": 1, "P": 12 - black_pawns, "G": 1, "S": 1, "N": 1, "L": 1},
    }
    return position


class MutualEntryTest(unittest.TestCase):
    def test_enemy_two_rank_boundary_and_phase(self):
        for black, white, phase, expected in (
            ("6f", "1a", "対局", False), ("6b", "1a", "対局", False),
            ("6f", "1e", "対局", False), ("6b", "1e", "対局", True),
            ("6a", "1f", "対局", True), ("6c", "1e", "対局", False),
            ("6b", "1d", "対局", False), ("6b", "1e", "配置", False),
            ("6b", None, "対局", False),
        ):
            with self.subTest(black=black, white=white, phase=phase):
                board = {black: "K"}
                if white is not None:
                    board[white] = "k"
                position = position_for(board)
                position.phase = phase
                self.assertEqual(is_mutual_entry(position), expected)

    def test_entry_exit_reentry_and_undo_follow_actual_moves(self):
        match = begin(position_for({"5c": "K", "1e": "k"}))
        for text, count in (
            ("5c6b", 0), ("1e2e", 1), ("6b5b", 2), ("2e1e", 3),
            ("5b5c", None), ("1e2e", None), ("5c5b", 0),
        ):
            play(match, [text])
            self.assertEqual(match.repetition_history.mutual_entry_plies, count)
        self.assertEqual(match.undo_moves(2), 2)
        self.assertIsNone(match.repetition_history.mutual_entry_plies)
        self.assertTrue(match.undo_move())
        self.assertEqual(match.repetition_history.mutual_entry_plies, 3)
        self.assertEqual(match.undo_moves(4), 4)
        self.assertIsNone(match.repetition_history.mutual_entry_plies)

    def test_threshold_then_undo_replay_and_avoid(self):
        match = begin(contested_position(), mutual_entry_enabled=True, mutual_entry_plies=2)
        settings = match.end_settings
        play(match, ["6b5b"])
        match.start_current_turn()
        self.assertEqual(match.repetition_history.mutual_entry_plies, 1)
        self.assertFalse(match.is_ended())
        play(match, ["1e2e"])
        self.assertEqual(match.result.reason, EndReason.MUTUAL_ENTRY)
        self.assertEqual(match.result.outcome, MatchOutcome.DRAW)
        self.assertIsNone(match.result.impasse)
        old_id = match._match_id
        self.assertTrue(match.undo_move())
        self.assertGreater(match._match_id, old_id)
        self.assertIs(match.end_settings, settings)
        self.assertEqual(match.repetition_history.mutual_entry_plies, 1)
        play(match, ["1e2e"])
        self.assertTrue(match.is_ended())
        match.undo_move()
        play(match, ["1e2d"])
        self.assertFalse(match.is_ended())
        self.assertIsNone(match.repetition_history.mutual_entry_plies)

    def test_reverse_check_keeps_scoring_on_hold_and_undo_restores_hold(self):
        # Use all the required inventory so that final scoring can succeed.
        position = position_for({"1b": "K", "1e": "k", "6d": "R", "5d": "b"})
        position.hands = {
            "black": {"P": 6, "G": 1, "S": 1, "N": 1, "L": 1},
            "white": {"P": 6, "G": 1, "S": 1, "N": 1, "L": 1},
        }
        match = begin(position, mutual_entry_enabled=True, mutual_entry_plies=1, impasse_scoring_enabled=True)
        for n, move in enumerate(("6d6e", "5d4e"), 1):
            play(match, [move])
            self.assertTrue(position.is_in_check())
            self.assertFalse(match.is_ended())
            self.assertEqual(match.repetition_history.mutual_entry_plies, n)
        play(match, ["1b2b"])
        self.assertEqual(match.result.impasse.points, ImpassePoints(15, 15))
        self.assertEqual(match.result.outcome, MatchOutcome.DRAW)
        self.assertIsNone(match.match_clock.current_side)
        self.assertTrue(match.undo_move())
        self.assertTrue(position.is_in_check())
        self.assertIsNone(match.result)
        self.assertEqual(match.repetition_history.mutual_entry_plies, 2)
        play(match, ["1b2b"])
        self.assertEqual(match.result.reason, EndReason.MUTUAL_ENTRY)

    def test_evading_check_outside_zone_resets(self):
        match = begin(position_for({"6b": "K", "1e": "k", "3d": "R"}),
                      mutual_entry_enabled=True, mutual_entry_plies=1)
        play(match, ["3d3e"])
        self.assertTrue(match.position.is_in_check())
        self.assertEqual(match.repetition_history.mutual_entry_plies, 1)
        play(match, ["1e2d"])
        self.assertFalse(match.is_ended())
        self.assertIsNone(match.repetition_history.mutual_entry_plies)

    def test_rollback_invalid_probe_and_old_request_do_not_add_a_ply(self):
        position = contested_position()
        match = new_match(position, black_ai=True)
        old_request = match._active_search
        match.set_match_clock(MatchClock({
            "time_mode": "byoyomi", "black_byoyomi_ms": 100, "lose_on_time": True,
        }))
        match.new_game(position, end_settings=EndSettings(True, 1))
        list(position.iter_legal_moves())
        self.assertFalse(match.submit_ai_move(old_request, move_from_usi("6b5b")))
        with patch.object(match.match_clock, "elapsed_ms", side_effect=[90, 101]):
            self.assertFalse(match.submit_ai_move(match._active_search, move_from_usi("6b5b")))
        self.assertEqual(match.result.reason, EndReason.TIMEOUT)
        self.assertEqual(match.repetition_history.mutual_entry_plies, 0)
        self.assertEqual(len(position.move_history), 0)
        match.new_game(position)
        self.assertFalse(match.submit_ai_move(match._active_search, move_from_usi("1e2e")))
        self.assertEqual(match.result.reason, EndReason.ILLEGAL_MOVE)
        self.assertEqual(match.repetition_history.mutual_entry_plies, 0)

    def test_initial_position_boundary_and_artificial_origin(self):
        match = new_match()
        play(match, RECORD[:12])
        self.assertEqual(len(match.repetition_history), 1)
        self.assertIsNone(match.repetition_history.mutual_entry_plies)
        self.assertTrue(match.undo_move())
        self.assertFalse(match.repetition_history)
        position = contested_position()
        self.assertTrue(position.do_move(move_from_usi("6b5b")))
        match.new_game(position)
        self.assertEqual(match.repetition_history.mutual_entry_plies, 0)
        self.assertTrue(match.undo_move())
        self.assertEqual(match.repetition_history.mutual_entry_plies, 0)
        match.new_game()
        self.assertFalse(match.repetition_history)

    def test_repetition_precedes_mutual_entry_and_never_scores(self):
        for repeat_at, reason in (
            (frozenset(), EndReason.REPETITION),
            (frozenset({"white"}), EndReason.PERPETUAL_CHECK),
        ):
            match = begin(contested_position(), mutual_entry_enabled=True, mutual_entry_plies=1,
                          impasse_scoring_enabled=True)
            with patch.object(match.repetition_history, "continuous_checkers", return_value=repeat_at):
                play(match, ["6b5b"])
            self.assertEqual(match.result.reason, reason)
            self.assertIsNone(match.result.impasse)

    def test_real_repetition_wins_priority_on_same_ply_as_mutual_entry(self):
        cases = (
            ({"6b": "K", "1e": "k"}, "6b5b 1e2e 5b6b 2e1e", EndReason.REPETITION),
            ({"6b": "K", "1e": "k", "2d": "R"}, "2d1d 1e2e 1d2d 2e1e", EndReason.PERPETUAL_CHECK),
        )
        for board, cycle, reason in cases:
            with self.subTest(reason=reason):
                position = position_for(board)
                match = begin(position, mutual_entry_enabled=True, mutual_entry_plies=12,
                              impasse_scoring_enabled=True)
                key = position.repetition_key()
                self.assertEqual(RepetitionEntry(0, key, mutual_entry_plies=0),
                                 RepetitionEntry(0, key, mutual_entry_plies=20))
                play(match, cycle.split() * 3)
                self.assertEqual(match.repetition_history.mutual_entry_plies, 12)
                self.assertEqual(match.repetition_history.occurrences(key), (0, 4, 8, 12))
                self.assertEqual(match.result.reason, reason)
                self.assertIsNone(match.result.impasse)

    def test_checkmate_precedes_threshold(self):
        match = begin(contested_position(), mutual_entry_enabled=True, mutual_entry_plies=1)
        with patch.object(match.position, "get_game_result", return_value="black"):
            play(match, ["6b5b"])
        self.assertEqual(match.result.reason, EndReason.CHECKMATE)


class ImpasseScoreTest(unittest.TestCase):
    def test_all_big_piece_pairs_score_15_each(self):
        for black in "RB":
            for white in "RB":
                with self.subTest(black=black, white=white):
                    position = Position()
                    for i, text in enumerate(RECORD[:12]):
                        if text[0] in "RB":
                            text = (white if i % 2 else black) + text[1:]
                        self.assertTrue(position.do_move(move_from_usi(text)))
                    self.assertEqual(score_impasse(position), ImpassePoints(15, 15))
                    self.assertFalse(any(position.hands.values()))

    def test_capture_promotion_and_drop_conserve_total(self):
        position = contested_position()
        position.board.update({"3d": "R", "3b": "s"})
        del position.hands["black"]["R"]
        del position.hands["white"]["S"]
        self.assertEqual(score_impasse(position), ImpassePoints(15, 15))
        self.assertTrue(position.do_move(move_from_usi("3d3b+")))
        self.assertEqual(position.board["3b"], "+R")
        self.assertEqual(score_impasse(position), ImpassePoints(16, 14))
        self.assertTrue(position.do_move(move_from_usi("1e2e")))
        self.assertTrue(position.do_move(move_from_usi("S*4d")))
        self.assertEqual(score_impasse(position), ImpassePoints(16, 14))

    def test_threshold_boundaries(self):
        for threshold, points, loser in (
            (1, ImpassePoints(1, 29), None), (1, ImpassePoints(0, 30), "black"),
            (13, ImpassePoints(13, 17), None), (13, ImpassePoints(18, 12), "white"),
            (14, ImpassePoints(14, 16), None), (14, ImpassePoints(13, 17), "black"),
            (15, ImpassePoints(15, 15), None), (15, ImpassePoints(16, 14), "white"),
        ):
            with self.subTest(threshold=threshold, points=points):
                self.assertEqual(adjudicate_impasse(points, threshold).loser, loser)
        self.assertIsNotNone(adjudicate_impasse(ImpassePoints(3, 3), 14).invalid_reason)

    def test_invalid_inventory_and_representation(self):
        changes = (
            lambda p: p.hands["black"].update(G=0, P=7),  # Still worth 30.
            lambda p: p.hands["black"].update(P=True),
            lambda p: p.hands["black"].update(P=6.0),
            lambda p: p.hands["black"].update(P=-1),
            lambda p: p.hands["black"].update(K=1),
            lambda p: p.hands["black"].update(P=0, **{"+P": 6}),
            lambda p: p.board.update({"6b": None}),
            lambda p: p.board.update({"3b": "K"}),
            lambda p: p.board.update({"3b": "w+k"}),
            lambda p: p.board.update({"3b": "X"}),
        )
        for change in changes:
            position = contested_position()
            change(position)
            with self.assertRaises(InvalidImpassePosition):
                score_impasse(position)

    def test_scoring_outcomes_and_invalid_position(self):
        for pawns, outcome in ((4, MatchOutcome.WHITE_WIN), (6, MatchOutcome.DRAW), (8, MatchOutcome.BLACK_WIN)):
            position = contested_position(pawns)
            match = begin(position, mutual_entry_enabled=True, mutual_entry_plies=1, impasse_scoring_enabled=True)
            play(match, ["6b5b"])
            self.assertEqual(match.result.outcome, outcome)
            self.assertEqual(match.result.impasse.points, ImpassePoints(pawns + 9, 21 - pawns))
            self.assertEqual(match.result.impasse.threshold, 14)
            with self.assertRaises(FrozenInstanceError):
                match.result.impasse.threshold = 15
        position = contested_position()
        position.hands["black"].update(G=0, P=7)
        match = begin(position, mutual_entry_enabled=True, mutual_entry_plies=1, impasse_scoring_enabled=True)
        play(match, ["6b5b"])
        self.assertEqual(match.result.reason, EndReason.MUTUAL_ENTRY)
        self.assertEqual(match.result.outcome, MatchOutcome.NO_OUTCOME)
        self.assertIsNotNone(match.result.impasse.invalid_reason)
        self.assertEqual(len(position.move_history), 1)

    def test_unexpected_scoring_exception_is_internal_error(self):
        match = begin(contested_position(), mutual_entry_enabled=True, mutual_entry_plies=1,
                      impasse_scoring_enabled=True)
        with patch("source.controller.match_controller.score_impasse", side_effect=RuntimeError("failure")):
            play(match, ["6b5b"])
        self.assertEqual(match.result.reason, EndReason.INTERNAL_ERROR)
        self.assertEqual(match.result.outcome, MatchOutcome.NO_OUTCOME)
        self.assertIsNone(match.result.impasse)

    def test_scoring_only_does_not_adjudicate(self):
        match = begin(contested_position(), mutual_entry_plies=1, impasse_scoring_enabled=True)
        play(match, ["6b5b"])
        self.assertIsNone(match.result)
        self.assertEqual(match.repetition_history.mutual_entry_plies, 1)


class EndSettingsTest(unittest.TestCase):
    def test_type_and_range_validation_even_when_disabled(self):
        for options in (
            {"mutual_entry_enabled": 1}, {"impasse_scoring_enabled": "false"},
            {"mutual_entry_plies": False}, {"mutual_entry_plies": 10001}, {"mutual_entry_plies": 0},
            {"impasse_threshold": 14.0}, {"impasse_threshold": "14"}, {"impasse_threshold": 16},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                EndSettings.from_mapping(options)
        settings = EndSettings.from_mapping({"mutual_entry_plies": 10000, "impasse_threshold": 1})
        self.assertEqual(settings, replace(EndSettings(), mutual_entry_plies=10000, impasse_threshold=1))
