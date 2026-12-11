from collections import Counter
from copy import deepcopy
import unittest

from source.core.move import Move
from source.core.position import Position
from source.core.rules import get_base_piece
from source.kifu.notation import (
    Ki2AmbiguousMoveError,
    Ki2MoveToken,
    Ki2NoLegalMoveError,
    Ki2SyntaxError,
    format_move,
    parse_move_token,
    resolve_move,
)


def _position(pieces, *, side="black", hand=None, big_pieces="RB"):
    board = Position.create_empty_board()
    board.update({"1f": "K", "6a": "k"})
    board.update(pieces)
    hands = {"black": {}, "white": {}}
    hands[side].update(hand or {})
    inventory = Counter({"P": 12, "G": 2, "S": 2, "N": 2, "L": 2})
    inventory.update(big_pieces)
    inventory.subtract(get_base_piece(piece) for piece in board.values() if piece is not None)
    inventory.subtract(hands[side])
    opponent = "white" if side == "black" else "black"
    hands[opponent].update({piece: count for piece, count in inventory.items() if count > 0})
    return Position.from_battle_state(board, hands, side)


class Ki2NotationTest(unittest.TestCase):
    def assert_notation(self, position, move, expected, previous_to=None):
        # Test each direction against a literal expectation supplied by the test.
        self.assertEqual(resolve_move(position, parse_move_token(expected), previous_to), move)
        formatted = format_move(position, move, previous_to)
        self.assertEqual(formatted, expected)
        self.assertEqual(resolve_move(position, parse_move_token(formatted), previous_to), move)

    def test_normal_move_and_both_side_markers(self):
        self.assert_notation(_position({"2e": "P"}), Move("2e", "2d"), "▲２四歩")
        self.assert_notation(_position({"2b": "p"}, side="white"), Move("2b", "2c"), "△２三歩")

    def test_same_accepts_space_and_no_space(self):
        position = _position({"2d": "P", "2c": "p"})
        self.assert_notation(position, Move("2d", "2c"), "▲同　歩", "2c")
        for spelling in ("▲同歩", "▲同 歩", "▲同　歩"):
            with self.subTest(spelling=spelling):
                self.assertEqual(resolve_move(position, parse_move_token(spelling), "2c"), Move("2d", "2c"))

    def test_first_move_cannot_use_same_destination(self):
        position = _position({"2d": "P"})
        for target in (None, "7c"):
            with self.subTest(target=target), self.assertRaises(Ki2SyntaxError):
                resolve_move(position, parse_move_token("▲同歩"), target)

    def test_uncontested_drop_omits_marker_but_accepts_it(self):
        position = _position({}, hand={"G": 1})
        drop = Move(None, "3d", drop_piece="G")
        self.assert_notation(position, drop, "▲３四金")
        self.assertEqual(resolve_move(position, parse_move_token("▲３四金打")), drop)

    def test_board_move_and_drop_with_the_same_kind_and_destination(self):
        position = _position({"3e": "G"}, hand={"G": 1})
        self.assert_notation(position, Move("3e", "3d"), "▲３四金")
        self.assert_notation(position, Move(None, "3d", drop_piece="G"), "▲３四金打")
        with self.assertRaises(Ki2NoLegalMoveError):
            resolve_move(position, parse_move_token("▲３四金引"))

    def test_modifier_never_falls_back_to_a_drop(self):
        position = _position({}, hand={"S": 1})
        self.assertEqual(resolve_move(position, parse_move_token("▲３四銀")), Move(None, "3d", drop_piece="S"))
        for spelling in ("▲３四銀上", "▲３四銀成", "▲３四銀不成"):
            with self.subTest(spelling=spelling), self.assertRaises(Ki2NoLegalMoveError):
                resolve_move(position, parse_move_token(spelling))

    def test_promote_nonpromotion_and_omitted_nonpromotion(self):
        position = _position({"2c": "P"})
        self.assert_notation(position, Move("2c", "2b", True), "▲２二歩成")
        self.assert_notation(position, Move("2c", "2b"), "▲２二歩")
        self.assertEqual(resolve_move(position, parse_move_token("▲２二歩不成")), Move("2c", "2b"))
        with self.assertRaises(Ki2NoLegalMoveError):
            resolve_move(_position({"2e": "P"}), parse_move_token("▲２四歩不成"))

    def test_forced_promotion_cannot_be_omitted(self):
        position = _position({"2b": "P"})
        self.assert_notation(position, Move("2b", "2a", True), "▲２一歩成")
        for spelling in ("▲２一歩", "▲２一歩不成"):
            with self.subTest(spelling=spelling), self.assertRaises(Ki2NoLegalMoveError):
                resolve_move(position, parse_move_token(spelling))

    def test_promotion_on_this_move_differs_from_already_promoted_piece(self):
        position = _position({"2d": "N", "5e": "+N"})
        self.assert_notation(position, Move("2d", "3b", True), "▲３二桂成")
        self.assert_notation(position, Move("5e", "5d"), "▲５四成桂")
        self.assertEqual(parse_move_token("▲５四圭"), Ki2MoveToken("black", "5d", "+N"))

    def test_left_and_right_are_relative_to_each_player(self):
        black = _position({"3e": "G", "5e": "G"})
        self.assert_notation(black, Move("3e", "4d"), "▲４四金右")
        self.assert_notation(black, Move("5e", "4d"), "▲４四金左")
        white = _position({"3b": "g", "5b": "g"}, side="white")
        self.assert_notation(white, Move("5b", "4c"), "△４三金右")
        self.assert_notation(white, Move("3b", "4c"), "△４三金左")

    def test_straight_when_another_piece_also_moves_forward(self):
        self.assert_notation(_position({"4e": "G", "5e": "G"}), Move("4e", "4d"), "▲４四金直")
        white = _position({"4b": "g", "3b": "g"}, side="white")
        self.assert_notation(white, Move("4b", "4c"), "△４三金直")

    def test_distinguishes_forward_sideways_and_backward(self):
        position = _position({"5e": "+P", "5d": "+P", "4c": "+P"})
        for move, spelling in (
            (Move("5e", "4d"), "▲４四と上"),
            (Move("5d", "4d"), "▲４四と寄"),
            (Move("4c", "4d"), "▲４四と引"),
        ):
            with self.subTest(spelling=spelling):
                self.assert_notation(position, move, spelling)

    def test_combines_left_and_motion_when_neither_alone_is_unique(self):
        position = _position({"5e": "+P", "5d": "+P", "3e": "+P"})
        self.assert_notation(position, Move("5e", "4d"), "▲４四と左上")
        self.assert_notation(position, Move("5d", "4d"), "▲４四と寄")
        self.assert_notation(position, Move("3e", "4d"), "▲４四と右")

    def test_dragon_and_horse_can_be_rightmost_on_destination_file(self):
        for piece, inventory, symbol in (("+R", "RR", "龍"), ("+B", "BB", "馬")):
            with self.subTest(piece=piece):
                position = _position({"5e": piece, "4e": piece}, big_pieces=inventory)
                self.assert_notation(position, Move("4e", "4d"), f"▲４四{symbol}右")
                self.assert_notation(position, Move("5e", "4d"), f"▲４四{symbol}左")
                with self.assertRaises(Ki2SyntaxError):
                    parse_move_token(f"▲４四{symbol}直")

    def test_promotion_alternatives_count_as_one_origin(self):
        position = _position({"3c": "S"})
        self.assert_notation(position, Move("3c", "4b", True), "▲４二銀成")
        self.assert_notation(position, Move("3c", "4b"), "▲４二銀")

    def test_direction_is_decided_before_filtering_promotion(self):
        # Only the bishop on f can promote. It is distinguished from the other bishop
        # by moving backwards, as in the GAT example △２二角引成.
        position = _position({"6f": "b", "1a": "b"}, side="white", big_pieces="BB")
        self.assert_notation(position, Move("6f", "2b", True), "△２二角引成")

    def test_illegal_check_exposure_and_wrong_side_are_rejected(self):
        position = _position({"1a": "r", "1e": "G"})
        for spelling in ("▲２五金", "△２五金", "▲３四銀"):
            with self.subTest(spelling=spelling), self.assertRaises(Ki2NoLegalMoveError):
                resolve_move(position, parse_move_token(spelling))
        with self.assertRaises(Ki2NoLegalMoveError):
            format_move(position, Move("1e", "2e"))

    def test_ambiguous_move_is_rejected_without_choosing_a_candidate(self):
        position = _position({"3e": "+P", "5e": "+P"})
        with self.assertRaises(Ki2AmbiguousMoveError):
            resolve_move(position, parse_move_token("▲４四と"))
        with self.assertRaises(Ki2AmbiguousMoveError):
            resolve_move(position, parse_move_token("▲４四と上"))

    def test_contradictory_or_invalid_modifiers_are_syntax_errors(self):
        for spelling in (
            "４四歩", "▲７四歩", "▲４七歩", "▲４四歩右左", "▲４四歩上引", "▲４四金右打",
            "▲４四角成打", "▲４四成桂成", "▲４四王打", "▲４四金直上", "▲４四龍直", "▲４四金\n△３三飛",
        ):
            with self.subTest(spelling=spelling), self.assertRaises(Ki2SyntaxError):
                parse_move_token(spelling)

    def test_placement_move_cannot_be_read_or_written_as_ki2(self):
        position = Position()
        with self.assertRaises(Ki2NoLegalMoveError):
            resolve_move(position, parse_move_token("▲２六金"))
        with self.assertRaises(Ki2NoLegalMoveError):
            format_move(position, Move(None, "2f", drop_piece="G"))

    def test_read_and_write_never_change_position_or_existing_history(self):
        position = _position({"2e": "P", "2c": "p"})
        self.assertTrue(position.do_move(Move("2e", "2d")))
        before = deepcopy(vars(position))
        self.assert_notation(position, Move("2c", "2d"), "△同　歩", "2d")
        with self.assertRaises(Ki2NoLegalMoveError):
            resolve_move(position, parse_move_token("△同歩不成"), "2d")
        self.assertEqual(vars(position), before)


if __name__ == "__main__":
    unittest.main()
