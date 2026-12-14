from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from source.controller.end_settings import Adjudication, EndSettings
from source.controller.match_controller import MatchResult
from source.core.move import Move
from source.kifu.ki2_diagnostics import Ki2SaveDiagnostic
from source.kifu.live_record import CapturedGameRecord


@dataclass(frozen=True)
class RematchRequest:
    series_id: int
    match_id: int
    method: Adjudication


@dataclass(frozen=True)
class FinishedMatch:
    series_id: int
    match_id: int
    settings: Mapping[str, object]
    end_settings: EndSettings
    moves: tuple[Move, ...]
    result: MatchResult
    clock_remaining: tuple[int, int] | None
    captured_record: CapturedGameRecord | None = None
    capture_error: Ki2SaveDiagnostic | None = None

    @property
    def plies(self) -> int:
        return len(self.moves)


def freeze_settings(value):
    if isinstance(value, dict):
        return MappingProxyType({key: freeze_settings(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_settings(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze_settings(item) for item in value)
    return value


def swap_player_settings(settings: dict[str, object]) -> dict[str, object]:
    swapped = settings.copy()
    for suffix in (
        "player", "name", "engine_path", "search_settings", "main_time_hour", "main_time_min",
        "byoyomi_ms", "byoyomi_sec", "increment_ms", "increment_sec",
    ):
        for source, target in (("black", "white"), ("white", "black")):
            key = f"{source}_{suffix}"
            destination = f"{target}_{suffix}"
            if key in settings:
                swapped[destination] = settings[key]
            else:
                swapped.pop(destination, None)
    return swapped
