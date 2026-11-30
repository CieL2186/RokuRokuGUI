from __future__ import annotations

from source.controller.match_clock import MatchClock, Side


FALLBACK_GO_COMMAND = "go depth 1"
MIN_SEARCH_RESPONSE_TIMEOUT_MS = 30_000
SEARCH_RESPONSE_GRACE_MS = 2_000


def build_search_limits(clock: MatchClock | None, side: Side) -> tuple[str, int, str | None]:
    """GUIスレッドで go、応答待ち時間、暫定切り替えの理由を確定する。"""
    budget = clock.turn_budget_ms(side) if clock is not None else None
    if clock is None or budget is None:
        return FALLBACK_GO_COMMAND, MIN_SEARCH_RESPONSE_TIMEOUT_MS, None

    if budget == 0 and not clock.lose_on_time:
        return (
            FALLBACK_GO_COMMAND,
            MIN_SEARCH_RESPONSE_TIMEOUT_MS,
            "手番の使用可能時間が0msで時間切れ負けが無効のため、暫定的に深さ1で探索します。",
        )

    timeout_ms = max(MIN_SEARCH_RESPONSE_TIMEOUT_MS, budget + SEARCH_RESPONSE_GRACE_MS)
    if clock.time_mode == "byoyomi":
        return f"go btime 0 wtime 0 byoyomi {budget}", timeout_ms, None

    balances = f"go btime {clock.remaining_ms['black']} wtime {clock.remaining_ms['white']}"
    if clock.time_mode == "increment":
        return (
            f"{balances} binc {clock.increment_ms['black']} winc {clock.increment_ms['white']}",
            timeout_ms,
            None,
        )
    return f"{balances} byoyomi 0", timeout_ms, None
