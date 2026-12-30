"""Format a USI principal variation on a detached 66 shogi position."""

from collections.abc import Callable
from dataclasses import dataclass

from source.core.move import Move
from source.engine.search_info import SearchContext, SearchPosition
from source.engine.usi_parser import move_from_usi
from source.kifu.model import PlacementMove
from source.kifu.notation import Ki2NotationError, format_move, format_placement


@dataclass(frozen=True, slots=True)
class PrincipalVariation:
    placements: tuple[str, ...]
    moves: tuple[str, ...]
    diagnostic: str | None = None


@dataclass(frozen=True, slots=True)
class PVDiagnostic:
    ply: int
    message: str


@dataclass(frozen=True, slots=True)
class PVStep:
    move: Move
    position: SearchPosition


@dataclass(frozen=True, slots=True)
class PVReplay:
    context: SearchContext
    tokens: tuple[str, ...]
    steps: tuple[PVStep, ...]
    diagnostic: PVDiagnostic | None
    terminal: str | None

    def position_at(self, ply: int) -> SearchPosition:
        if type(ply) is not int or not 0 <= ply <= len(self.steps):
            raise ValueError("PV再生の手数が範囲外です。")
        return self.steps[ply - 1].position if ply else self.context.position


def prepare_pv_replay(
    context: SearchContext, tokens: tuple[str, ...], *, truncated: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> PVReplay | None:
    """Freeze a PV and reconstruct its legal prefix for independent playback."""
    tokens = tuple(tokens)
    steps: list[PVStep] = []
    walk = _walk_pv(context, tokens, truncated=truncated, cancelled=cancelled, steps=steps)
    if walk is None:
        return None
    _, _, diagnostic, terminal = walk
    return PVReplay(context, tokens, tuple(steps), diagnostic, terminal)


def format_principal_variation(
    context: SearchContext, tokens: tuple[str, ...], *, truncated: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> PrincipalVariation | None:
    walk = _walk_pv(context, tokens, truncated=truncated, cancelled=cancelled, format_labels=True)
    if walk is None:
        return None
    placements, moves, diagnostic, _ = walk
    return PrincipalVariation(placements, moves, diagnostic.message if diagnostic is not None else None)


def _walk_pv(
    context: SearchContext, tokens: tuple[str, ...], *, truncated: bool, cancelled: Callable[[], bool] | None,
    format_labels: bool = False, steps: list[PVStep] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], PVDiagnostic | None, str | None] | None:
    seed = context.position
    position = seed.to_position()
    previous_to = None
    if seed.phase == "対局" and context.phase_ply != 1 and seed.previous_move is not None:
        previous_to = seed.previous_move.to_square

    placements, moves = [], []
    # A repeated battle position can reuse its label, but every move is still applied
    # through do_move. The previous destination determines the notation for 同.
    notation = {}
    diagnostic = None
    terminal = None
    for index, token in enumerate(tokens, 1):
        if cancelled is not None and cancelled():
            return None
        placing = position.phase == "配置"
        labels = placements if placing else moves
        if token in ("resign", "win"):
            terminal = token
            if format_labels:
                labels.append("投了" if token == "resign" else "勝利宣言")
            if index < len(tokens) or truncated:
                diagnostic = PVDiagnostic(index + 1, f"PV {index + 1}手目以降は特殊応答 {token} の後にあります。")
            break
        try:
            move = move_from_usi(token)
        except ValueError:
            diagnostic = PVDiagnostic(index, f"PV {index}手目のUSI着手が不正です（{token[:32]}）。")
            break
        try:
            if format_labels and placing:
                label = format_placement(PlacementMove(position.side_to_move, move.drop_piece, move.to_square))
            elif format_labels:
                key = position.repetition_key(), previous_to, move
                label = notation.get(key)
                if label is None:
                    label = format_move(position, move, previous_to, show_nonpromotion=True)
                    if len(notation) < 64:
                        notation[key] = label
            applied = position.do_move(move)
        except (Ki2NotationError, ValueError) as error:
            action = "表記" if format_labels else "再現"
            diagnostic = PVDiagnostic(index, f"PV {index}手目を{action}できません（{token}）。{error}")
            break
        if not applied:
            diagnostic = PVDiagnostic(index, f"PV {index}手目はこの局面の合法手ではありません（{token}）。")
            break
        if format_labels:
            labels.append(label)
        if steps is not None:
            steps.append(PVStep(move, SearchPosition.capture(position)))
        previous_to = None if placing else move.to_square
    else:
        if truncated:
            diagnostic = PVDiagnostic(len(tokens) + 1, f"保持上限のためPV {len(tokens)}手目までを表示しています。")
    return tuple(placements), tuple(moves), diagnostic, terminal
