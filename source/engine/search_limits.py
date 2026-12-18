from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum

from source.controller.match_clock import MatchClock, Side
from source.engine.usi_parser import MAX_SEARCH_CANDIDATES


FALLBACK_SEARCH_DEPTH = 1
FALLBACK_GO_COMMAND = f"go depth {FALLBACK_SEARCH_DEPTH}"
MIN_SEARCH_RESPONSE_TIMEOUT_MS = 30_000
SEARCH_RESPONSE_GRACE_MS = 2_000
DEFAULT_SEARCH_RESPONSE_LIMIT_MINUTES = 60
MIN_SEARCH_RESPONSE_LIMIT_MINUTES = 1
MAX_SEARCH_RESPONSE_LIMIT_MINUTES = 1_440
MS_PER_MINUTE = 60_000
ZERO_BUDGET_MOVETIME_MS = 300


class SearchMode(Enum):
    CLOCK = "clock"
    DEPTH = "depth"
    NODES = "nodes"
    MOVETIME = "movetime"


class AnalysisSearchMode(Enum):
    MOVETIME = "movetime"
    DEPTH = "depth"
    NODES = "nodes"
    INFINITE = "infinite"


SEARCH_MODE_LABELS = {
    SearchMode.CLOCK: "対局時計に従う",
    SearchMode.DEPTH: "固定探索深さ",
    SearchMode.NODES: "固定ノード数",
    SearchMode.MOVETIME: "固定思考時間",
}
# 初期値、最小値、最大値
SEARCH_VALUE_LIMITS = {
    SearchMode.DEPTH: (4, 1, 245),
    SearchMode.NODES: (372_000, 1, 2_147_483_647),
    SearchMode.MOVETIME: (300, 1, 86_400_000),
}
FIXED_WORK_MODES = (SearchMode.DEPTH, SearchMode.NODES)
TIMED_CLOCK_MODES = ("main_time", "byoyomi", "increment")


@dataclass(frozen=True, slots=True)
class SearchSettings:
    mode: SearchMode
    value: int | None = None
    response_limit_ms: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, SearchMode):
            raise ValueError("探索方式が不正です。")
        if self.mode == SearchMode.CLOCK:
            if self.value is not None:
                raise ValueError("対局時計に従う方式には探索値を指定できません。")
        else:
            _, minimum, maximum = SEARCH_VALUE_LIMITS[self.mode]
            if type(self.value) is not int or not minimum <= self.value <= maximum:
                unit = "ms" if self.mode == SearchMode.MOVETIME else ""
                raise ValueError(f"{SEARCH_MODE_LABELS[self.mode]}は {minimum}〜{maximum}{unit} の整数で指定してください。")

        if self.response_limit_ms is not None:
            if self.mode not in FIXED_WORK_MODES:
                raise ValueError("通信監視上限は固定探索深さ・固定ノード数で指定できます。")
            minimum_ms = MIN_SEARCH_RESPONSE_LIMIT_MINUTES * MS_PER_MINUTE
            maximum_ms = MAX_SEARCH_RESPONSE_LIMIT_MINUTES * MS_PER_MINUTE
            if type(self.response_limit_ms) is not int or not minimum_ms <= self.response_limit_ms <= maximum_ms:
                raise ValueError(f"通信監視上限は {minimum_ms}〜{maximum_ms}ms の整数で指定してください。")


def validate_search_settings(settings: object, time_mode: str) -> SearchSettings:
    if not isinstance(settings, SearchSettings):
        raise ValueError("有効な探索設定を指定してください。")
    if settings.mode == SearchMode.CLOCK and time_mode not in TIMED_CLOCK_MODES:
        raise ValueError("時間制限なしでは固定探索深さ・固定ノード数・固定思考時間のいずれかを選んでください。")
    return settings


def _time_response_timeout_ms(budget_ms: int) -> int:
    return max(MIN_SEARCH_RESPONSE_TIMEOUT_MS, budget_ms + SEARCH_RESPONSE_GRACE_MS)


def effective_search_settings(clock: MatchClock | None, settings: SearchSettings | None) -> SearchSettings:
    if settings is not None:
        if isinstance(settings, SearchSettings) and settings.mode in FIXED_WORK_MODES and settings.response_limit_ms is None:
            return replace(settings, response_limit_ms=DEFAULT_SEARCH_RESPONSE_LIMIT_MINUTES * MS_PER_MINUTE)
        return settings
    if clock is not None and clock.time_mode in TIMED_CLOCK_MODES:
        return SearchSettings(SearchMode.CLOCK)
    return SearchSettings(SearchMode.DEPTH, FALLBACK_SEARCH_DEPTH)


def _fixed_search_limits(settings: SearchSettings) -> tuple[str, int]:
    assert settings.value is not None
    if settings.mode == SearchMode.MOVETIME:
        return f"go movetime {settings.value}", _time_response_timeout_ms(settings.value)
    assert settings.mode in FIXED_WORK_MODES and settings.response_limit_ms is not None
    return f"go {settings.mode.value} {settings.value}", settings.response_limit_ms


@dataclass(frozen=True, slots=True)
class AnalysisSearchSettings:
    mode: AnalysisSearchMode = AnalysisSearchMode.MOVETIME
    value: int | None = None
    multipv: int = 3
    response_limit_ms: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, AnalysisSearchMode):
            raise ValueError("検討の探索方式が不正です。")
        if type(self.multipv) is not int or not 1 <= self.multipv <= MAX_SEARCH_CANDIDATES:
            raise ValueError(f"検討の候補数は1〜{MAX_SEARCH_CANDIDATES}の整数で指定してください。")
        if self.mode is AnalysisSearchMode.INFINITE:
            if self.value is not None or self.response_limit_ms is not None:
                raise ValueError("無制限探索には探索値や探索応答期限を指定できません。")
            return
        mode = SearchMode(self.mode.value)
        if self.value is None:
            value = 1000 if mode is SearchMode.MOVETIME else SEARCH_VALUE_LIMITS[mode][0]
            object.__setattr__(self, "value", value)
        SearchSettings(mode, self.value, self.response_limit_ms)

    def limits(self) -> tuple[str, int | None]:
        if self.mode is AnalysisSearchMode.INFINITE:
            return "go infinite", None
        settings = SearchSettings(SearchMode(self.mode.value), self.value, self.response_limit_ms)
        return _fixed_search_limits(effective_search_settings(None, settings))


def build_search_limits(
    clock: MatchClock | None, side: Side, settings: SearchSettings | None = None, *,
    elapsed_ms: int = 0,
) -> tuple[str, int, str | None]:
    """GUIスレッドで go、応答待ち時間、暫定切り替えの理由を確定する。"""
    implicit = settings is None
    settings = effective_search_settings(clock, settings)
    if implicit and settings.mode == SearchMode.DEPTH:
        return FALLBACK_GO_COMMAND, MIN_SEARCH_RESPONSE_TIMEOUT_MS, None
    validate_search_settings(settings, clock.time_mode if clock is not None else "none")
    if settings.mode in (SearchMode.MOVETIME, *FIXED_WORK_MODES):
        command, timeout = _fixed_search_limits(settings)
        return command, timeout, None

    budget = clock.turn_budget_ms(side) if clock is not None else None
    if clock is None or budget is None:
        return FALLBACK_GO_COMMAND, MIN_SEARCH_RESPONSE_TIMEOUT_MS, None
    budget = max(0, budget - elapsed_ms)

    if budget == 0 and not clock.lose_on_time:
        return (
            f"go movetime {ZERO_BUDGET_MOVETIME_MS}",
            _time_response_timeout_ms(ZERO_BUDGET_MOVETIME_MS),
            f"手番の使用可能時間が0msで時間切れ負けが無効のため、暫定的に {ZERO_BUDGET_MOVETIME_MS}ms で探索します。",
        )

    timeout_ms = _time_response_timeout_ms(budget)
    if clock.time_mode == "byoyomi":
        return f"go btime 0 wtime 0 byoyomi {budget}", timeout_ms, None

    balances = clock.snapshot_remaining()
    if clock.time_mode == "increment":
        increments = clock.increment_ms.copy()
        increments[side] = min(increments[side], budget)
        balances[side] = budget - increments[side]
        return (
            f"go btime {balances['black']} wtime {balances['white']} "
            f"binc {increments['black']} winc {increments['white']}",
            timeout_ms,
            None,
        )
    balances[side] = budget
    return f"go btime {balances['black']} wtime {balances['white']} byoyomi 0", timeout_ms, None
