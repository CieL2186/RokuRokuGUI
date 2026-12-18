"""SFEN serialization for a validated 66-shogi position."""

from source.core.position import Position
from source.core.rules import get_base_piece, get_piece_side, is_promoted


_FILES = "654321"
_RANKS = "abcdef"
_HAND_ORDER = "RBGSNLPK"


def encode_sfen(position: Position, next_ply: int) -> str:
    if type(next_ply) is not int or next_ply < 1:
        raise ValueError("SFENの手数は1以上の整数が必要です。")

    ranks = []
    for rank in _RANKS:
        tokens = []
        blanks = 0
        for file in _FILES:
            piece = position.board[file + rank]
            if piece is None:
                blanks += 1
                continue
            if blanks:
                tokens.append(str(blanks))
                blanks = 0
            kind = get_base_piece(piece)
            if get_piece_side(piece) == "white":
                kind = kind.lower()
            tokens.append("+" + kind if is_promoted(piece) else kind)
        if blanks:
            tokens.append(str(blanks))
        ranks.append("".join(tokens))

    hands = []
    for side in ("black", "white"):
        for kind in _HAND_ORDER:
            count = position.hands[side].get(kind, 0)
            if count:
                token = kind if side == "black" else kind.lower()
                hands.append(f"{count}{token}" if count > 1 else token)
    turn = {"black": "b", "white": "w"}[position.side_to_move]
    return f"{'/'.join(ranks)} {turn} {''.join(hands) or '-'} {next_ply}"
