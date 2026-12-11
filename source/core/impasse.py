"""Optional mutual-entry and impasse rules for the 6x6 GUI."""

from collections import Counter
from dataclasses import dataclass
import re

from source.core import rules
from source.core.position import Position


_SIDES = ("black", "white")
_POINTS = dict(K=0, R=5, B=5, G=1, S=1, N=1, L=1, P=1)
_BOARD_PIECE = re.compile(r"(?:\+?[KRBGSNLPkrbgsnlp]|[bw]\+?[KRBGSNLP])")


@dataclass(frozen=True)
class ImpassePoints:
    black: int
    white: int


@dataclass(frozen=True)
class ImpasseDecision:
    threshold: int
    points: ImpassePoints | None = None
    loser: str | None = None
    invalid_reason: str | None = None


class InvalidImpassePosition(ValueError):
    """A position cannot be scored using the normal 6x6 inventory."""


def is_mutual_entry(position: Position) -> bool:
    if position.phase != "対局":
        return False
    for side in _SIDES:
        square = rules.find_king_square(position, side)
        if square is None or not rules.is_promotion_zone(side, square):
            return False
    return True


def score_impasse(position: Position) -> ImpassePoints:
    if position.phase != "対局":
        raise InvalidImpassePosition("配置完了後の局面を使用してください。")
    if position.board.keys() != Position.create_empty_board().keys():
        raise InvalidImpassePosition("盤面のマスが不正です。")

    inventory = Counter()
    kings = Counter()
    scores = dict.fromkeys(_SIDES, 0)
    for square, piece in position.board.items():
        if piece is None:
            continue
        if not isinstance(piece, str) or not _BOARD_PIECE.fullmatch(piece):
            raise InvalidImpassePosition(f"{square}の駒の表現が不正です。")
        kind = rules.get_base_piece(piece)
        side = rules.get_piece_side(piece)
        if kind in ("G", "K") and rules.is_promoted(piece):
            raise InvalidImpassePosition(f"{square}の成り状態が不正です。")
        if kind == "K":
            kings[side] += 1
        inventory[kind] += 1
        scores[side] += _POINTS[kind]

    if any(kings[side] != 1 for side in _SIDES):
        raise InvalidImpassePosition("先手玉と後手玉が盤上に各1枚必要です。")
    if position.hands.keys() != scores.keys():
        raise InvalidImpassePosition("持ち駒の所属が不正です。")
    for side, hand in position.hands.items():
        if not isinstance(hand, dict):
            raise InvalidImpassePosition("持ち駒の形式が不正です。")
        for kind, count in hand.items():
            if kind not in _POINTS or kind == "K" or type(count) is not int or count < 0:
                raise InvalidImpassePosition("持ち駒の駒種または枚数が不正です。")
            inventory[kind] += count
            scores[side] += _POINTS[kind] * count

    expected = {"P": 12, "G": 2, "S": 2, "N": 2, "L": 2}
    if (any(inventory[kind] != count for kind, count in expected.items())
            or inventory["R"] + inventory["B"] != 2):
        raise InvalidImpassePosition("盤上と持ち駒の合計が66将棋の駒の在庫と一致しません。")
    if sum(scores.values()) != 30:
        raise InvalidImpassePosition("盤上と持ち駒の合計が30点ではありません。")
    return ImpassePoints(scores["black"], scores["white"])


def adjudicate_impasse(points: ImpassePoints, threshold: int) -> ImpasseDecision:
    black_below = points.black < threshold
    white_below = points.white < threshold
    if black_below and white_below:
        return ImpasseDecision(threshold, points, invalid_reason="双方が基準点未満です。")
    if min(points.black, points.white) < 0 or points.black + points.white != 30:
        return ImpasseDecision(threshold, points, invalid_reason="得点の内訳または合計が不正です。")
    loser = "black" if black_below else "white" if white_below else None
    return ImpasseDecision(threshold, points, loser=loser)
