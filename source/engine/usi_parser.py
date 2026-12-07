from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re

from source.core.move import Move


class ResponseKind(Enum):
    USI_OK = "usiok"
    READY_OK = "readyok"
    BEST_MOVE = "bestmove"
    INFO = "info"
    OTHER = "other"


@dataclass(frozen=True)
class USIResponse:
    kind: ResponseKind
    text: str


class BestMoveKind(Enum):
    MOVE = "move"
    RESIGN = "resign"
    WIN = "win"
    INVALID = "invalid"


@dataclass(frozen=True)
class BestMoveResponse:
    kind: BestMoveKind
    move: Move | None = None


class USIParser:
    @staticmethod
    def parse(line: str) -> USIResponse:
        parts = line.split(maxsplit=1)
        command = parts[0] if parts else ""
        text = parts[1] if len(parts) == 2 else ""
        try:
            kind = ResponseKind(command)
        except ValueError:
            kind = ResponseKind.OTHER
        return USIResponse(kind, text)

    @staticmethod
    def parse_bestmove(text: str) -> BestMoveResponse:
        parts = text.split()
        if parts == ["resign"]:
            return BestMoveResponse(BestMoveKind.RESIGN)
        if parts == ["win"]:
            return BestMoveResponse(BestMoveKind.WIN)
        if len(parts) != 1 and not (len(parts) == 3 and parts[1] == "ponder"):
            return BestMoveResponse(BestMoveKind.INVALID)
        try:
            move = move_from_usi(parts[0])
            if len(parts) == 3:
                move_from_usi(parts[2])
        except ValueError:
            return BestMoveResponse(BestMoveKind.INVALID)
        return BestMoveResponse(BestMoveKind.MOVE, move)


def move_from_usi(text: str) -> Move:
    if text == "resign":
        raise ValueError("Engine resigned.")

    if re.fullmatch(r"[A-Z]\*[1-6][a-f]", text):
        return Move(from_square=None, to_square=text[2:], drop_piece=text[0])

    if not re.fullmatch(r"[1-6][a-f][1-6][a-f]\+?", text):
        raise ValueError(f"Invalid bestmove response: {text}")

    return Move(from_square=text[:2], to_square=text[2:4], promote=text.endswith("+"))
