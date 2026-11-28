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


def move_from_usi(text: str) -> Move:
    if text == "resign":
        raise ValueError("Engine resigned.")

    if re.fullmatch(r"[A-Z]\*[1-6][a-f]", text):
        return Move(from_square=None, to_square=text[2:], drop_piece=text[0])

    if not re.fullmatch(r"[1-6][a-f][1-6][a-f]\+?", text):
        raise ValueError(f"Invalid bestmove response: {text}")

    return Move(from_square=text[:2], to_square=text[2:4], promote=text.endswith("+"))
