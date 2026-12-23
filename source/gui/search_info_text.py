from source.engine.search_info import CentipawnScore, MateScore, SearchContext, SearchEngine
from source.engine.usi_parser import ScoreBound, WDLKind, WinDrawLoss


SIDE_NAMES = {"black": "先手", "white": "後手"}
_BOUND_NAMES = {ScoreBound.LOWER: "下限", ScoreBound.UPPER: "上限"}


def engine_name(engine: SearchEngine) -> str:
    return engine.identity.name or engine.executable_name or "名称未取得"


def target_text(context: SearchContext) -> str:
    phase = context.position.phase
    if context.phase_ply is not None:
        phase += f"{context.phase_ply}手目"
    return f"{phase}・通算{context.target_ply}手目"


def search_root_text(context: SearchContext) -> str:
    phase = context.position.phase
    if context.phase_ply is not None:
        plies = context.phase_ply - 1
        if phase == "対局" and plies == 0 and context.confirmed_plies > 0:
            return f"配置完了・対局0手（通算{context.confirmed_plies}手確定）"
        phase += f"{plies}手確定"
    return f"{phase}（通算{context.confirmed_plies}手確定）"


def probability_text(value: int) -> str:
    return f"{value / 10:.1f}%"


def wdl_text(wdl: WinDrawLoss | None, *, compact: bool = False) -> str:
    values = (("—",) * 3 if wdl is None else
              tuple(probability_text(value) for value in (wdl.win, wdl.draw, wdl.loss)))
    labels = ("先手", "引分", "後手") if compact else ("先手勝率", "引き分け確率", "後手勝率")
    return "　".join(f"{name} {value}" for name, value in zip(labels, values))


def wdl_source_text(wdl: WinDrawLoss, engine: SearchEngine) -> str:
    kind = {
        WDLKind.DECISIVE: "探索判定", WDLKind.EXPERIMENTAL: "試験的推定",
        WDLKind.OFFICIAL: "正式な推定", WDLKind.UNCLASSIFIED: "未分類の推定",
    }[wdl.kind]
    startup = f"起動世代 {engine.generation}"
    if engine.run_id is not None:
        startup += f"・起動ID {engine.run_id[:8]}"
    label = f"{kind}｜{engine_name(engine)}（{startup}）｜MODEL_ID {wdl.model_id}"
    if wdl.experimental is not None:
        label += f"｜照合ID {wdl.experimental.manifest_sha256[:8]}"
    return label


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
