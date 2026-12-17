"""Per-match autosave preferences and immutable terminal requests."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from source.kifu.ki2_diagnostics import Ki2SaveDiagnostic
from source.kifu.ki2_writer import PLACEMENT_OMISSION, Ki2OutputFormat, PlacementOutputFormat, SaveFormat
from source.kifu.live_record import CapturedGameRecord, CapturedPlacementRecord


# An approval covers exactly the v1 fields listed in the settings dialog.
BASIC_AUTOSAVE_OMISSIONS = (
    "players.black.kind", "players.black.engine", "players.black.search",
    "players.white.kind", "players.white.engine", "players.white.search",
    "clock_settings", "clock_snapshot", "end_settings",
    "result.state", "result.reason", "result.adjudication", "result.impasse",
)
BASIC_APPROVAL_VERSION = 2


@dataclass(frozen=True, slots=True)
class AutosaveSettings:
    enabled: bool = False
    directory: Path | None = None
    format: Ki2OutputFormat = Ki2OutputFormat.ENRICHED
    interrupted: bool = False
    basic_approval_version: int = 0

    @property
    def approved_omissions(self) -> tuple[str, ...]:
        if self.format is not Ki2OutputFormat.BASIC:
            return ()
        if self.basic_approval_version == BASIC_APPROVAL_VERSION:
            return (*BASIC_AUTOSAVE_OMISSIONS, PLACEMENT_OMISSION)
        if self.basic_approval_version == 1:
            return BASIC_AUTOSAVE_OMISSIONS
        return ()


@dataclass(frozen=True, slots=True)
class AutosaveEvent:
    key: tuple[int, int]
    game_number: int
    plies: int
    ended_at: datetime
    settings: AutosaveSettings
    captured: CapturedGameRecord | CapturedPlacementRecord | None
    error: Ki2SaveDiagnostic | None = None
    closing: bool = False

    @property
    def output_format(self) -> SaveFormat:
        if isinstance(self.captured, CapturedPlacementRecord) and self.settings.format is Ki2OutputFormat.ENRICHED:
            return PlacementOutputFormat.JSON
        return self.settings.format
