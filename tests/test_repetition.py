"""Committed position history, repetition adjudication and undo."""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason, GameState, MatchController, MatchOutcome
from source.controller.repetition_history import RepetitionEntry, RepetitionHistory
from source.core.position import Position
from source.engine.usi_parser import move_from_usi


ROOT = Path(__file__).resolve().parents[1]
NORMAL = "6f5f 1a2a 5f6f 2a1a".split()
ALTERNATE = "6f6e 1a1b 6e6f 1b1a".split()
BLACK_CHECKS = "2b1b 1a2a 1b2b 2a1a".split()
WHITE_CHECKS = "2e1e 1f2f 1e2e 2f1f".split()


def position_for(board, side="black"):
    position = Position()
    position.board = position.create_empty_board() | board
    position.hands = {"black": {}, "white": {}}
    position.phase = "対局"
    position.side_to_move = side
    return position


def new_match(position=None, *, black_ai=False, white_ai=False, **clock_settings):
    match = MatchController(on_game_over=Mock())
    match.setup_players(Mock(is_human=not black_ai), Mock(is_human=not white_ai))
    match.set_match_clock(MatchClock(clock_settings))
    match.new_game(position)
    return match


def play(match, moves):
    for text in moves:
        move = move_from_usi(text)
        if match.current_player().is_human:
            accepted = match.submit_move(move)
        else:
            accepted = match.submit_ai_move(match._active_search, move)
        if not accepted:
            raise AssertionError(f"Rejected {text}: {match.result}")


class RepetitionTest(unittest.TestCase):
    def test_position_key_normalizes_order_representation_and_zeros(self):
        original = position_for({"6f": "K", "1a": "k", "3d": "+p"})
        original.hands["black"] = {"B": 1, "P": 2}
        key = original.repetition_key()
        copy = deepcopy(original)
        copy.board = dict(reversed(list(copy.board.items())))
        copy.board["3d"] = "w+P"
        copy.hands["black"] = {"P": 2, "B": 1, "L": 0}
        copy.move_history.append(move_from_usi("P*1c"))
        self.assertEqual(copy.repetition_key(), key)
        for attribute, value in (
            ("board", original.board | {"3d": "p"}),
            ("board", original.board | {"3d": "+P"}),
            ("board", original.board | {"3d": "+l"}),
            ("board", original.board | {"3d": None, "3c": "+p"}),
            ("hands", {"black": {"R": 1, "P": 2}, "white": {}}),
            ("hands", {"black": {"B": 1, "P": 1}, "white": {}}),
            ("hands", {"black": {"B": 1, "P": 2}, "white": {"L": 1}}),
            ("side_to_move", "white"),
        ):
            changed = deepcopy(original)
            setattr(changed, attribute, value)
            self.assertNotEqual(changed.repetition_key(), key)
        original.board["3d"] = None
        original.hands["black"].clear()
        self.assertEqual(copy.repetition_key(), key)

    def test_normal_repetition_with_different_move_sequences(self):
        position = position_for({"6f": "K", "1a": "k"})
        match = new_match(position)
        history = match.repetition_history
        key = position.repetition_key()
        self.assertEqual(history.occurrences(key), (0,))
        for index, cycle in enumerate((NORMAL, ALTERNATE, NORMAL), 1):
            play(match, cycle)
            self.assertEqual(history.occurrences(key), tuple(range(0, 4 * index + 1, 4)))
            self.assertEqual(match.is_ended(), index == 3)
        self.assertEqual(match.result.reason, EndReason.REPETITION)
        self.assertEqual(match.result.outcome, MatchOutcome.DRAW)
        self.assertIsNone(match.match_clock.current_side)
        match.on_game_over.assert_called_once_with("draw")
        self.assertEqual(len(position.move_history), 12)

    def test_undo_preserves_occurrences_across_new_match_id(self):
        position = position_for({"6f": "K", "1a": "k"})
        match = new_match(position, white_ai=True)
        key = position.repetition_key()
        play(match, NORMAL * 3)
        stale = match._search_id
        old_id = match._match_id
        history = match.repetition_history
        self.assertEqual(match.undo_moves(2), 2)
        self.assertIs(match.repetition_history, history)
        self.assertGreater(match._match_id, old_id)
        self.assertEqual(history.occurrences(key), (0, 4, 8))
        self.assertIsNone(match.result)
        self.assertEqual(match._search_id, stale)
        play(match, NORMAL[-2:])
        self.assertEqual(match.result.reason, EndReason.REPETITION)
        self.assertEqual(match.undo_moves(1), 1)
        play(match, ["2a3a"])
        self.assertFalse(match.is_ended())
        self.assertEqual(history.occurrences(key), (0, 4, 8))

    def test_each_side_can_lose_by_perpetual_check_and_replay_after_undo(self):
        cases = (
            ({"6f": "K", "1a": "k", "2b": "R"}, "black", BLACK_CHECKS, MatchOutcome.WHITE_WIN),
            ({"6a": "k", "1f": "K", "2e": "r"}, "white", WHITE_CHECKS, MatchOutcome.BLACK_WIN),
        )
        for board, side, cycle, outcome in cases:
            with self.subTest(side=side):
                match = new_match(position_for(board, side))
                key = match.position.repetition_key()
                play(match, cycle * 3)
                self.assertEqual(match.result.reason, EndReason.PERPETUAL_CHECK)
                self.assertEqual((match.result.side, match.result.outcome), (side, outcome))
                self.assertEqual(match.current_side(), side)
                self.assertTrue(match.undo_move())
                self.assertEqual(match.repetition_history.occurrences(key), (0, 4, 8))
                play(match, cycle[-1:])
                self.assertEqual(match.result.reason, EndReason.PERPETUAL_CHECK)

    def test_fourth_occurrence_can_be_created_by_checker(self):
        position = position_for({"6f": "K", "1a": "k", "2b": "R"})
        self.assertTrue(position.do_move(move_from_usi(BLACK_CHECKS[0])))
        match = new_match(position)
        cycle = BLACK_CHECKS[1:] + BLACK_CHECKS[:1]
        play(match, cycle * 3)
        self.assertTrue(position.is_in_check())
        self.assertEqual(match.result.reason, EndReason.PERPETUAL_CHECK)
        self.assertEqual(match.result.side, "black")

    def test_one_quiet_move_in_interval_prevents_perpetual_check(self):
        position = position_for({"6f": "K", "1a": "k", "2b": "R"})
        match = new_match(position)
        mixed = "2b3b 1a2a 3b2b 2a1a".split()
        play(match, BLACK_CHECKS + mixed + BLACK_CHECKS)
        self.assertEqual(match.result.reason, EndReason.REPETITION)
        self.assertEqual(match.result.outcome, MatchOutcome.DRAW)

    def test_interval_excludes_move_that_created_first_occurrence(self):
        position = position_for({"6f": "K", "1a": "k"})
        key = position.repetition_key()
        alternate = position_for({"5f": "K", "1a": "k"}, "white").repetition_key()
        history = RepetitionHistory()
        earlier = position_for({"6e": "K", "1a": "k"}, "white").repetition_key()
        history.append(RepetitionEntry(1, earlier, "black", False))
        history.append(RepetitionEntry(2, key, "white", False))
        for ply in range(3, 9):
            history.append(RepetitionEntry(ply, alternate if ply % 2 else key,
                                           "black" if ply % 2 else "white", True))
        self.assertEqual(history.continuous_checkers(), frozenset({"black", "white"}))
        history.truncate(7)
        self.assertIsNone(history.continuous_checkers())
        history.append(RepetitionEntry(8, key, "white", False))
        self.assertEqual(history.continuous_checkers(), frozenset({"black"}))

    def test_mutual_checks_stop_without_outcome(self):
        match = new_match(position_for({"6f": "K", "1a": "k"}))
        match.state = GameState.READY
        with patch.object(match.repetition_history, "continuous_checkers",
                          return_value=frozenset({"black", "white"})):
            match.start_current_turn()
        self.assertEqual(match.result.reason, EndReason.MUTUAL_PERPETUAL_CHECK)
        self.assertEqual(match.result.outcome, MatchOutcome.NO_OUTCOME)
        match.on_game_over.assert_called_once_with(None)

    def test_placement_boundary_and_reseed_after_injected_history(self):
        record = json.loads((ROOT / "stage4-results/nnue-mate-history.json").read_text(encoding="utf-8"))
        match = new_match()
        play(match, record[:11])
        self.assertFalse(match.repetition_history)
        play(match, record[11:12])
        key = match.position.repetition_key()
        self.assertEqual(match.repetition_history.occurrences(key), (12,))
        self.assertTrue(match.undo_move())
        self.assertFalse(match.repetition_history)
        play(match, record[11:16])
        position = match.position
        old_key = position.repetition_key()
        match.new_game(position)
        self.assertEqual(len(match.repetition_history), 1)
        self.assertEqual(match.repetition_history.occurrences(old_key), (16,))
        self.assertTrue(match.undo_move())
        self.assertEqual(match.repetition_history.occurrences(old_key), ())
        self.assertEqual(match.repetition_history.occurrences(position.repetition_key()), (15,))
        match.new_game()
        self.assertFalse(match.repetition_history)

    def test_invalid_rollback_probe_and_resignation_do_not_add_history(self):
        position = position_for({"6f": "K", "1a": "k"})
        match = new_match(position, time_mode="byoyomi", black_byoyomi_ms=100, lose_on_time=True)
        key = position.repetition_key()
        list(position.iter_legal_moves())
        with patch.object(match.match_clock, "elapsed_ms", return_value=0):
            self.assertFalse(match.submit_move(move_from_usi("1a2a")))
        self.assertEqual(len(match.repetition_history), 1)
        with patch.object(match.match_clock, "elapsed_ms", side_effect=[90, 101]):
            self.assertFalse(match.submit_move(move_from_usi(NORMAL[0])))
        self.assertEqual(match.result.reason, EndReason.TIMEOUT)
        self.assertEqual(position.repetition_key(), key)
        self.assertEqual(match.repetition_history.occurrences(key), (0,))
        match.new_game(position)
        self.assertTrue(match.submit_human_resignation(match.human_turn()))
        self.assertEqual(len(match.repetition_history), 1)
        match.interrupt("late")
        self.assertEqual(match.result.reason, EndReason.RESIGNATION)


if __name__ == "__main__":
    unittest.main()
