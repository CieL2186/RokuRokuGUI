"""Per-match autosave preferences and immutable terminal requests."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from source.kifu.ki2_diagnostics import Ki2SaveDiagnostic
from source.kifu.ki2_writer import Ki2OutputFormat
from source.kifu.live_record import CapturedGameRecord


# An approval covers exactly the v1 fields listed in the settings dialog.
BASIC_AUTOSAVE_OMISSIONS = (
    "players.black.kind", "players.black.engine", "players.black.search",
    "players.white.kind", "players.white.engine", "players.white.search",
    "clock_settings", "clock_snapshot", "end_settings",
    "result.state", "result.reason", "result.adjudication", "result.impasse",
)
BASIC_APPROVAL_VERSION = 1


@dataclass(frozen=True, slots=True)
class AutosaveSettings:
    enabled: bool = False
    directory: Path | None = None
    format: Ki2OutputFormat = Ki2OutputFormat.ENRICHED
    interrupted: bool = False
    basic_approval_version: int = 0

    @property
    def approved_omissions(self) -> tuple[str, ...]:
        if self.format is Ki2OutputFormat.BASIC and self.basic_approval_version == BASIC_APPROVAL_VERSION:
            return BASIC_AUTOSAVE_OMISSIONS
        return ()


@dataclass(frozen=True, slots=True)
class AutosaveEvent:
    key: tuple[int, int]
    game_number: int
    plies: int
    ended_at: datetime
    settings: AutosaveSettings
    captured: CapturedGameRecord | None
    error: Ki2SaveDiagnostic | None = None
    closing: bool = False
