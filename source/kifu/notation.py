"""Parse and format individual KI2 moves against a 66 shogi battle position."""

from __future__ import annotations

from dataclasses import dataclass
import re

from source.core import rules
from source.core.move import Move
from source.core.position import Position
from source.kifu.model import PlacementMove


_SIDES = {"▲": "black", "△": "white"}
_SIDE_SYMBOLS = {side: symbol for symbol, side in _SIDES.items()}
_FILES = "１２３４５６"
_RANKS = "一二三四五六"
_PIECE_NAMES = {
    "K": "玉", "R": "飛", "B": "角", "G": "金", "S": "銀", "N": "桂", "L": "香", "P": "歩",
    "+R": "龍", "+B": "馬", "+S": "成銀", "+N": "成桂", "+L": "成香", "+P": "と",
}
_PIECES = {name: piece for piece, name in _PIECE_NAMES.items()}
_PIECES.update({"王": "K", "竜": "+R", "全": "+S", "圭": "+N", "杏": "+L"})
_PIECE_PATTERN = "|".join(sorted(_PIECES, key=len, reverse=True))
_MOVE_TOKEN = re.compile(
    rf"(?P<side>[▲△])(?P<to>[1-6{_FILES}][{_RANKS}]|同[ \t　]*)"
    rf"(?P<piece>{_PIECE_PATTERN})(?P<relative>[右左直]?)(?P<motion>[上寄引]?)(?P<action>不成|成|打)?"
)
_STRAIGHT_PIECES = frozenset({"G", "S", "+P", "+L", "+N", "+S"})
_PROMOTABLE = frozenset("PLNSBR")
_DRAGON_HORSE = frozenset({"+R", "+B"})


class Ki2NotationError(ValueError):
    """An individual KI2 move could not be read or written."""


class Ki2SyntaxError(Ki2NotationError):
    """The token or its modifiers are malformed."""


class Ki2NoLegalMoveError(Ki2NotationError):
    """No legal move matches the notation in this position."""


class Ki2AmbiguousMoveError(Ki2NotationError):
    """More than one legal move matches the notation in this position."""


@dataclass(frozen=True, slots=True)
class Ki2MoveToken:
    side: str
    to_square: str | None  # None denotes 同.
    piece: str             # Kind before the move, including any existing promotion.
    relative: str = ""
    motion: str = ""
    action: str | None = None

    def __post_init__(self) -> None:
        if (self.side not in _SIDE_SYMBOLS or self.piece not in _PIECE_NAMES
                or (self.to_square is not None and not _is_square(self.to_square))):
            raise Ki2SyntaxError("手番・移動先・駒種のいずれかが不正です。")
        if (self.relative not in ("", "右", "左", "直") or self.motion not in ("", "上", "寄", "引")
                or self.action not in (None, "成", "不成", "打")):
            raise Ki2SyntaxError("着手の修飾語が不正です。")
        if self.relative == "直" and (self.motion or self.piece not in _STRAIGHT_PIECES):
            raise Ki2SyntaxError("この着手に「直」は使えません。")
        if self.action == "打" and (self.relative or self.motion or self.piece.startswith("+") or self.piece == "K"):
            raise Ki2SyntaxError("駒打ちの駒種または修飾語が不正です。")
        if self.action in ("成", "不成") and self.piece not in _PROMOTABLE:
            raise Ki2SyntaxError("この駒に「成」・「不成」は使えません。")


def _is_square(square: object) -> bool:
    return isinstance(square, str) and re.fullmatch(r"[1-6][a-f]", square) is not None


def parse_move_token(text: str) -> Ki2MoveToken:
    """Read one token including ▲ or △, with no dependence on a position."""
    match = _MOVE_TOKEN.fullmatch(text.strip(" \t　")) if isinstance(text, str) else None
    if match is None:
        raise Ki2SyntaxError(f"KI2の着手表記が不正です: {text!r}")
    side, target, name, relative, motion, action = match.groups()
    square = None if target.startswith("同") else f"{int(target[0])}{'abcdef'[_RANKS.index(target[1])]}"
    return Ki2MoveToken(_SIDES[side], square, _PIECES[name], relative, motion, action)


@dataclass(frozen=True, slots=True)
class _Origin:
    moves: tuple[Move, ...]
    relative: str
    motion: str

    def matches(self, relative: str, motion: str) -> bool:
        return (not relative or self.relative == relative) and (not motion or self.motion == motion)


def _piece_kind(piece: str) -> str:
    return ("+" if rules.is_promoted(piece) else "") + rules.get_base_piece(piece)


def _classify_candidates(
    position: Position, target: str, piece: str,
) -> tuple[tuple[_Origin, ...], Move | None]:
    if position.get_phase() != "対局":
        raise Ki2NoLegalMoveError("KI2の着手は配置完了後の局面で使用してください。")

    from_squares: dict[str, list[Move]] = {}
    # Only moves of this kind to this square can affect KI2 disambiguation.
    # Use the normal legality check for the remaining candidates, including drops.
    side = position.get_side_to_move()
    for square, board_piece in position.board.items():
        if board_piece is None or rules.get_piece_side(board_piece) != side or _piece_kind(board_piece) != piece:
            continue
        for move in rules.generate_pseudo_legal_moves_from(position, square, side):
            if move.to_square == target and position.is_legal_move(move):
                from_squares.setdefault(square, []).append(move)

    drop = None
    if piece in _PROMOTABLE or piece == "G":
        candidate = Move(None, target, drop_piece=piece)
        if position.is_legal_move(candidate):
            drop = candidate

    # Normalize coordinates to the mover's perspective before comparing origins.
    orientation = 1 if position.get_side_to_move() == "black" else -1
    files = tuple(orientation * int(square[0]) for square in from_squares)
    rightmost_file = min(files, default=0)
    leftmost_file = max(files, default=0)
    origins = []
    for square, moves in from_squares.items():
        forward = orientation * (ord(square[1]) - ord(target[1]))
        motion = "上" if forward > 0 else "引" if forward < 0 else "寄"
        relative = ""
        if piece in _DRAGON_HORSE:
            # Even a piece on the destination file can be the rightmost or leftmost.
            file = orientation * int(square[0])
            if rightmost_file != leftmost_file:
                relative = "右" if file == rightmost_file else "左"
        else:
            across = orientation * (int(target[0]) - int(square[0]))
            if across:
                relative = "右" if across > 0 else "左"
            elif forward == 1 and piece in _STRAIGHT_PIECES:
                relative = "直"
        origins.append(_Origin(tuple(moves), relative, motion))
    return tuple(origins), drop


def resolve_move(position: Position, token: Ki2MoveToken, previous_to: str | None = None) -> Move:
    """Return the sole matching legal move without applying it."""
    target = token.to_square
    if target is None:
        if previous_to is None or not _is_square(previous_to):
            raise Ki2SyntaxError("「同」には直前の着手の移動先が必要です。")
        target = previous_to
    if token.side != position.get_side_to_move():
        raise Ki2NoLegalMoveError("着手側と局面の手番が一致しません。")

    origins, drop = _classify_candidates(position, target, token.piece)
    return _resolve_candidates(token, origins, drop)


def _resolve_candidates(token: Ki2MoveToken, origins: tuple[_Origin, ...], drop: Move | None) -> Move:
    if token.action == "打":
        candidates = [] if drop is None else [drop]
    elif not origins and not (token.relative or token.motion or token.action):
        candidates = [] if drop is None else [drop]
    else:
        # Choose the board-move route before filtering directions and promotion.
        # A failed modifier must never fall back to a drop.
        candidates = [
            move
            for origin in origins
            if origin.matches(token.relative, token.motion)
            and (token.action != "不成" or any(move.promote for move in origin.moves))
            for move in origin.moves
            if move.promote == (token.action == "成")
        ]
    if not candidates:
        raise Ki2NoLegalMoveError("表記に一致する合法手がありません。")
    if len(candidates) != 1:
        raise Ki2AmbiguousMoveError("表記に一致する合法手が複数あります。")
    return candidates[0]


def _format_direction(origins: tuple[_Origin, ...], origin: _Origin) -> str:
    if len(origins) == 1:
        return ""
    if sum(candidate.matches("", origin.motion) for candidate in origins) == 1:
        return origin.motion
    if origin.relative and sum(candidate.matches(origin.relative, "") for candidate in origins) == 1:
        return origin.relative
    if origin.relative and sum(candidate.matches(origin.relative, origin.motion) for candidate in origins) == 1:
        return origin.relative + origin.motion
    raise Ki2AmbiguousMoveError("この着手の移動元をKI2表記で区別できません。")


def _square_text(square: str) -> str:
    file, rank = square
    return _FILES[int(file) - 1] + _RANKS[ord(rank) - ord("a")]


def format_placement(move: PlacementMove) -> str:
    return _SIDE_SYMBOLS[move.side] + _square_text(move.to_square) + _PIECE_NAMES[move.piece]


def format_move(
    position: Position, move: Move, previous_to: str | None = None, *,
    show_nonpromotion: bool = False,
) -> str:
    """Format a legal move, optionally showing an explicitly declined promotion."""
    if not _is_square(move.to_square):
        raise Ki2NoLegalMoveError("着手の移動先が盤外です。")
    if move.is_drop:
        piece = move.drop_piece
    else:
        board_piece = position.get_piece_at(move.from_square) if move.from_square is not None else None
        piece = _piece_kind(board_piece) if board_piece is not None else None
    if piece not in _PIECE_NAMES:
        raise Ki2NoLegalMoveError("動かす駒がありません。")

    origins, drop = _classify_candidates(position, move.to_square, piece)
    if move.is_drop:
        if drop != move:
            raise Ki2NoLegalMoveError("駒打ちが合法ではありません。")
        suffix = "打" if origins else ""
    else:
        origin = next((candidate for candidate in origins if move in candidate.moves), None)
        if origin is None:
            raise Ki2NoLegalMoveError("盤上の着手が合法ではありません。")
        suffix = _format_direction(origins, origin) + ("成" if move.promote else "")
        if show_nonpromotion and not move.promote and any(candidate.promote for candidate in origin.moves):
            suffix += "不成"

    if move.to_square == previous_to:
        target = "同" if suffix else "同　"
    else:
        target = _square_text(move.to_square)
    side = position.get_side_to_move()
    text = _SIDE_SYMBOLS[side] + target + _PIECE_NAMES[piece] + suffix
    # Reuse the same candidates before applying the move. This also checks the
    # reader's one-move grammar without generating legal moves a second time.
    parsed = parse_move_token(text)
    try:
        resolved = _resolve_candidates(parsed, origins, drop)
    except Ki2NoLegalMoveError as exc:
        raise Ki2SyntaxError("生成したKI2表記から着手を復元できません。") from exc
    if (parsed.side != side or (parsed.to_square or previous_to) != move.to_square
            or parsed.piece != piece or resolved != move):
        raise Ki2SyntaxError("生成したKI2表記が別の着手を指しています。")
    return text
