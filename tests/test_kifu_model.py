from dataclasses import FrozenInstanceError, replace
from datetime import datetime
import unittest

from source.core.move import Move
from source.core.position import Position
from source.engine.search_limits import SearchMode, SearchSettings
from source.kifu.model import (
    ClockMode,
    ClockSampleKind,
    EngineIdentity,
    GameRecord,
    ImpasseScore,
    InitialPosition,
    PlayerKind,
    RecordMetadata,
    RecordOutcome,
    RecordState,
    RecordedAdjudication,
    RecordedClockSettings,
    RecordedClockSnapshot,
    RecordedEndReason,
    RecordedEndSettings,
    RecordedPlayer,
    RecordedResult,
    SeatTimes,
)


def _placed_position() -> Position:
    position = Position()
    for file, black, white in zip("654321", "KGSNLR", "KGSNLB", strict=True):
        for square, piece in ((file + "f", black), (file + "a", white)):
            if not position.do_move(Move(None, square, drop_piece=piece)):
                raise AssertionError(f"unexpected placement rejection: {piece}*{square}")
    return position


class InitialPositionTest(unittest.TestCase):
    def setUp(self):
        self.live = _placed_position()
        self.board = self.live.get_board()
        self.hands = self.live.get_hands()

    def test_restores_battle_in_fixed_square_order_without_placement_history(self):
        reversed_board = dict(reversed(tuple(self.board.items())))
        start = InitialPosition.from_state(reversed_board, self.hands, "black")
        restored = start.to_position()

        self.assertEqual(restored.get_board(), self.board)
        self.assertEqual(tuple(restored.board), tuple(Position.create_empty_board()))
        self.assertEqual(start.squares, tuple(self.board.values()))
        self.assertEqual(restored.get_phase(), "対局")
        self.assertEqual(restored.get_side_to_move(), "black")
        self.assertEqual(restored.get_move_history(), [])
        self.assertFalse(restored.undo_move())
        self.assertEqual(len(self.live.get_move_history()), 12)

    def test_departed_position_and_its_input_do_not_share_mutable_storage(self):
        self.board["1a"] = None
        self.hands["black"]["B"] = 1
        start = InitialPosition.from_state(self.board, self.hands, "black")
        restored = start.to_position()
        self.board["6f"] = None
        self.hands["black"]["B"] = 0
        restored.set_piece_at("5f", None)
        restored.hands["black"]["B"] = 0

        next_position = start.to_position()
        self.assertEqual(next_position.get_piece_at("6f"), "K")
        self.assertEqual(next_position.get_piece_at("5f"), "G")
        self.assertEqual(next_position.get_hand_count("black", "B"), 1)
        self.assertEqual(self.live.get_piece_at("1a"), "b")

    def test_mappings_and_nested_hand_entries_are_copied_and_normalized(self):
        self.board["1a"] = None
        entries = [["B", 1], ["P", 0]]
        start = InitialPosition(list(self.board.values()), entries, [], "white")
        entries[0][1] = 0
        self.assertEqual(start.black_hand, (("B", 1),))
        self.assertEqual(start.white_hand, ())
        with self.assertRaises(FrozenInstanceError):
            start.squares = ()
        with self.assertRaises(ValueError):
            replace(start, black_hand=(("B", 1), ("B", 1)))

    def test_rejects_missing_and_invalid_squares(self):
        wrong_square = self.board.copy()
        wrong_square["7a"] = wrong_square.pop("6a")
        for board in (dict(tuple(self.board.items())[:-1]), wrong_square):
            with self.subTest(coordinates=board.keys()), self.assertRaises(ValueError):
                Position.from_battle_state(board, self.hands, "black")
        with self.assertRaises(ValueError):
            InitialPosition(tuple(self.board.values())[:-1], (), (), "black")

    def test_rejects_invalid_board_pieces_and_missing_or_duplicate_kings(self):
        for square, piece in (("5f", "X"), ("5f", "+G"), ("5f", "w+K"), ("6a", None), ("5a", "k"), ("5f", "wG ")):
            with self.subTest(square=square, piece=piece), self.assertRaises(ValueError):
                Position.from_battle_state(self.board | {square: piece}, self.hands, "black")

    def test_rejects_invalid_hands_and_wrong_global_inventory(self):
        for hands in (
            {"black": {}}, {"black": [], "white": {}}, {"black": {"K": 1}, "white": {}},
            {"black": {"+P": 1}, "white": {}}, {"black": {"p": 1}, "white": {}},
            {"black": {"P": True}, "white": {}}, {"black": {"P": -1}, "white": {}},
            {"black": {"R": 1}, "white": {}}, {"black": {"P": 1}, "white": {}},
        ):
            with self.subTest(hands=hands), self.assertRaises(ValueError):
                Position.from_battle_state(self.board, hands, "black")
        with self.assertRaises(ValueError):
            Position.from_battle_state(self.board | {"5f": None}, self.hands, "black")

    def test_accepts_two_big_pieces_in_one_hand_and_promoted_board_pieces(self):
        self.board.update({"1a": None, "1f": None, "4b": "+p", "2e": "b+P"})
        self.hands["black"].update({"R": 1, "B": 1})
        restored = Position.from_battle_state(self.board, self.hands, "white", promotion_ranks=2)
        self.assertEqual(restored.get_hands(), self.hands)
        self.assertEqual(restored.get_piece_at("4b"), "+p")
        self.assertEqual(restored.get_side_to_move(), "white")

    def test_accepts_both_players_choosing_the_same_big_piece(self):
        for black, white in (("R", "r"), ("B", "b")):
            with self.subTest(big_piece=black):
                board = self.board | {"1a": white, "1f": black}
                restored = Position.from_battle_state(board, self.hands, "black")
                self.assertEqual(restored.get_board(), board)

    def test_rejects_unknown_turn_and_promotion_rank(self):
        for side, ranks in (("other", 2), ("black", 3), ("black", 2.0), ("black", True)):
            with self.subTest(side=side, ranks=ranks), self.assertRaises(ValueError):
                Position.from_battle_state(self.board, self.hands, side, promotion_ranks=ranks)


class GameRecordTest(unittest.TestCase):
    def setUp(self):
        position = _placed_position()
        self.start = InitialPosition.from_state(position.get_board(), position.get_hands(), "black")

    def test_zero_move_win_preserves_unknown_reason(self):
        result = RecordedResult(RecordState.FINISHED, RecordOutcome.WHITE_WIN)
        record = GameRecord(self.start, result=result)
        self.assertEqual(record.plies, 0)
        self.assertEqual(record.result.outcome, RecordOutcome.WHITE_WIN)
        self.assertIsNone(record.result.reason)

    def test_draw_abort_unfinished_unknown_and_no_outcome_stay_distinct(self):
        results = {
            RecordedResult(),
            RecordedResult(RecordState.IN_PROGRESS),
            RecordedResult(RecordState.INTERRUPTED),
            RecordedResult(RecordState.FINISHED, RecordOutcome.NO_OUTCOME, RecordedEndReason.ENGINE_ERROR),
            RecordedResult(RecordState.FINISHED, RecordOutcome.DRAW),
        }
        self.assertEqual(len(results), 5)

    def test_rejects_inconsistent_state_outcome_reason_or_adjudication(self):
        for fields in (
            (RecordState.UNKNOWN, RecordOutcome.BLACK_WIN),
            (RecordState.IN_PROGRESS, None, RecordedEndReason.RESIGNATION),
            (RecordState.INTERRUPTED, RecordOutcome.DRAW),
            (RecordState.FINISHED, None),
            (RecordState.FINISHED, RecordOutcome.NO_OUTCOME, RecordedEndReason.INTERRUPTED),
            (RecordState.FINISHED, RecordOutcome.DRAW, RecordedEndReason.TIMEOUT),
            (RecordState.FINISHED, RecordOutcome.BLACK_WIN, RecordedEndReason.ENGINE_ERROR),
            (RecordState.FINISHED, RecordOutcome.DRAW, RecordedEndReason.REPETITION, RecordedAdjudication.BLACK_LOSES),
            (RecordState.FINISHED, RecordOutcome.BLACK_WIN, RecordedEndReason.RESIGNATION, RecordedAdjudication.RESTART),
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                RecordedResult(*fields)

    def test_impasse_outcome_is_checked_against_points_and_rule(self):
        score = ImpasseScore(threshold=14, black_points=17, white_points=13, valid=True)
        result = RecordedResult(
            RecordState.FINISHED, RecordOutcome.BLACK_WIN, RecordedEndReason.MUTUAL_ENTRY,
            RecordedAdjudication.IMPASSE, score,
        )
        self.assertEqual(result.impasse, score)
        with self.assertRaises(ValueError):
            replace(result, outcome=RecordOutcome.WHITE_WIN)
        with self.assertRaises(ValueError):
            replace(result, adjudication=RecordedAdjudication.SWAP)
        invalid = replace(result, impasse=ImpasseScore(threshold=14, valid=False), outcome=RecordOutcome.NO_OUTCOME)
        self.assertFalse(invalid.impasse.valid)

    def test_move_sequence_is_copied_and_contains_frozen_moves(self):
        move = Move("1e", "1d")
        moves = [move]
        record = GameRecord(self.start, moves)
        moves.clear()
        self.assertEqual(record.plies, 1)
        self.assertEqual(record.moves, (move,))
        with self.assertRaises(FrozenInstanceError):
            move.to_square = "2d"
        with self.assertRaises(FrozenInstanceError):
            record.moves = ()
        for invalid in (Move("7a", "1a"), Move(None, "1a", drop_piece="K"), Move(None, "1a", True, "P")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                GameRecord(self.start, [invalid])

    def test_metadata_preserves_unknown_zero_false_and_empty_string(self):
        settings = RecordedEndSettings(mutual_entry_enabled=False)
        clock = RecordedClockSettings(ClockMode.INCREMENT, main=SeatTimes(0), lose_on_time=False)
        snapshot = RecordedClockSnapshot(ClockSampleKind.SAVE, SeatTimes(200, 500), "black", 0)
        record = GameRecord(
            self.start,
            black=RecordedPlayer("", PlayerKind.AI, EngineIdentity("NNUE"), SearchSettings(SearchMode.DEPTH, 2)),
            started_at=datetime(2026, 3, 4, 10, 30),
            metadata=RecordMetadata(clock_settings=clock, clock_snapshot=snapshot, end_settings=settings),
        )
        self.assertEqual(record.black.name, "")
        self.assertIsNone(record.white.name)
        self.assertEqual(record.metadata.clock_settings.main, SeatTimes(0, None))
        self.assertIs(record.metadata.clock_settings.lose_on_time, False)
        self.assertIs(record.metadata.end_settings.mutual_entry_enabled, False)
        self.assertIsNone(record.metadata.end_settings.mutual_entry_plies)
        self.assertEqual(record.metadata.clock_snapshot.committed, SeatTimes(200, 500))
        self.assertEqual(record.metadata.clock_snapshot.visible_remaining_ms, 0)
        with self.assertRaises(FrozenInstanceError):
            record.metadata.clock_snapshot.committed.black_ms = 999

    def test_rejects_inconsistent_or_mutable_metadata(self):
        with self.assertRaises(ValueError):
            RecordedClockSnapshot(ClockSampleKind.END, SeatTimes(0, 0), "white", 0)
        with self.assertRaises(ValueError):
            RecordedClockSnapshot(ClockSampleKind.SAVE, visible_remaining_ms=1)
        with self.assertRaises(ValueError):
            SeatTimes(False)
        with self.assertRaises(ValueError):
            RecordMetadata(version=2)
        with self.assertRaises(ValueError):
            RecordMetadata(clock_settings={})
        with self.assertRaises(ValueError):
            RecordedPlayer(kind=PlayerKind.HUMAN, engine=EngineIdentity("NNUE"))


if __name__ == "__main__":
    unittest.main()
