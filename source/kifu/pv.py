"""Format a USI principal variation on a detached 66 shogi position."""

from collections.abc import Callable
from dataclasses import dataclass

from source.core.position import Position
from source.engine.search_info import SearchContext
from source.engine.usi_parser import move_from_usi
from source.kifu.model import PlacementMove
from source.kifu.notation import Ki2NotationError, format_move, format_placement


@dataclass(frozen=True, slots=True)
class PrincipalVariation:
    placements: tuple[str, ...]
    moves: tuple[str, ...]
    diagnostic: str | None = None


def format_principal_variation(
    context: SearchContext, tokens: tuple[str, ...], *, truncated: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> PrincipalVariation | None:
    seed = context.position
    position = Position(keep_undo=False)
    position.board = dict(seed.board)
    position.hands = {"black": dict(seed.black_hand), "white": dict(seed.white_hand)}
    position.phase = seed.phase
    position.side_to_move = seed.side_to_move
    previous_to = None
    if seed.phase == "対局" and context.phase_ply != 1 and seed.previous_move is not None:
        previous_to = seed.previous_move.to_square

    placements, moves = [], []
    diagnostic = None
    for index, token in enumerate(tokens, 1):
        if cancelled is not None and cancelled():
            return None
        placing = position.phase == "配置"
        labels = placements if placing else moves
        if token in ("resign", "win"):
            labels.append("投了" if token == "resign" else "勝利宣言")
            if index < len(tokens) or truncated:
                diagnostic = f"PV {index + 1}手目以降は特殊応答 {token} の後にあります。"
            break
        try:
            move = move_from_usi(token)
        except ValueError:
            diagnostic = f"PV {index}手目のUSI着手が不正です（{token[:32]}）。"
            break
        try:
            if placing:
                label = format_placement(PlacementMove(position.side_to_move, move.drop_piece, move.to_square))
            else:
                label = format_move(position, move, previous_to, show_nonpromotion=True)
            if not position.do_move(move):
                diagnostic = f"PV {index}手目はこの局面の合法手ではありません（{token}）。"
                break
        except (Ki2NotationError, ValueError) as error:
            diagnostic = f"PV {index}手目を表記できません（{token}）。{error}"
            break
        labels.append(label)
        previous_to = None if placing else move.to_square
    else:
        if truncated:
            diagnostic = f"保持上限のためPV {len(tokens)}手目までを表示しています。"
    return PrincipalVariation(tuple(placements), tuple(moves), diagnostic)
