from __future__ import annotations

from dataclasses import dataclass

from source.engine.search_info import SearchPosition
from source.engine.search_request import AnalysisPositionId


@dataclass(frozen=True, slots=True)
class AnalysisTarget:
    """A verified USI position command and its matching, immutable search position."""

    position_command: str
    position: SearchPosition
    confirmed_plies: int
    phase_ply: int | None = None
    position_id: AnalysisPositionId | None = None

    def __post_init__(self) -> None:
        command = self.position_command
        if (not command.isascii() or not command.isprintable()
                or not (command == "position startpos" or command.startswith(("position startpos moves ", "position sfen ")))):
            raise ValueError("検討には単一行のUSI局面コマンドが必要です。")
        if self.position.phase not in ("配置", "対局") or self.position.side_to_move not in ("black", "white"):
            raise ValueError("検討局面のフェーズまたは手番が不正です。")
        if type(self.confirmed_plies) is not int or self.confirmed_plies < 0:
            raise ValueError("検討局面の確定手数が不正です。")
        if self.phase_ply is not None and (type(self.phase_ply) is not int or self.phase_ply < 1):
            raise ValueError("検討局面のフェーズ内着手番号が不正です。")
