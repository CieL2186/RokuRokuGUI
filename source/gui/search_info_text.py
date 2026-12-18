from source.engine.search_info import CentipawnScore, MateScore, SearchContext, SearchEngine
from source.engine.usi_parser import ScoreBound


SIDE_NAMES = {"black": "先手", "white": "後手"}
_BOUND_NAMES = {ScoreBound.LOWER: "下限", ScoreBound.UPPER: "上限"}


def engine_name(engine: SearchEngine) -> str:
    return engine.identity.name or engine.executable_name or "名称未取得"


def target_text(context: SearchContext) -> str:
    phase = context.position.phase
    if context.phase_ply is not None:
        phase += f"{context.phase_ply}手目"
    return f"{phase}・通算{context.target_ply}手目"


def score_text(score: CentipawnScore | MateScore | None, *, short: bool = False) -> str:
    if score is None:
        return "評価値未取得"
    if isinstance(score, CentipawnScore):
        limit = {ScoreBound.LOWER: "≥ ", ScoreBound.UPPER: "≤ "}.get(score.bound, "")
        value = f"{score.value:+d}" if score.value else "0"
        return f"{limit}{value.replace('-', '−')} cp"
    winner = SIDE_NAMES.get(score.winning_side)
    if winner is None:
        label = "詰み（勝ち側不明）"
    elif score.plies is None:
        label = f"{winner}勝ちの詰み（手数不明）" if not short else f"{winner}詰み"
    elif score.plies == 0:
        label = f"{winner}勝ち（既に詰み）"
    else:
        label = f"{winner}が{score.plies}手で詰ます" if not short else f"{winner}詰み{score.plies}手"
    bound = _BOUND_NAMES.get(score.bound)
    return f"{label}（{bound}）" if bound else label
