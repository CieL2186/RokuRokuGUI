from dataclasses import dataclass
from enum import Enum, auto

from source.controller.match_controller import MatchResult


class InterruptionOrigin(Enum):
    MANUAL = auto()
    NEW_GAME = auto()
    APPLICATION_EXIT = auto()


@dataclass(frozen=True, slots=True)
class GameResult:
    series_id: int
    match_id: int
    result: MatchResult
    black_name: str
    white_name: str
    phase: str
    placement_plies: int | None
    battle_plies: int | None
    placement_complete: bool
    undo_plies: int
    interruption: InterruptionOrigin | None
    auto_display: bool = True
    autosave_enabled: bool = False
    autosave_eligible: bool = False
    autosave_exclusion: str | None = None

    @property
    def key(self) -> tuple[int, int]:
        return self.series_id, self.match_id
