from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re

from source.core.move import Move


MAX_SEARCH_INFO_BYTES = 16 * 1024
MAX_SEARCH_CANDIDATES = 8
MAX_PV_MOVES = 256
WDL_OPTION_NAME = "RokuRokuShowWDL"
EXPERIMENTAL_WDL_OPTION = "RokuRokuAllowExperimentalWDL"
EXPERIMENTAL_MODEL_ID = "exp-m5500k-selfplay-12k-pv1-placement-r1"
EXPERIMENTAL_NODES = 12_000
EXPERIMENTAL_PLACEMENT_MOVES = range(5, 13)
WDL_MODEL_ID_PATTERN = r"[A-Za-z0-9_.-]{1,64}"
_MAX_INFO_INTEGER = (1 << 63) - 1


class ResponseKind(Enum):
    ID = "id"
    OPTION = "option"
    USI_OK = "usiok"
    READY_OK = "readyok"
    BEST_MOVE = "bestmove"
    INFO = "info"
    OTHER = "other"


@dataclass(frozen=True)
class USIResponse:
    kind: ResponseKind
    text: str


@dataclass(frozen=True, slots=True)
class USIIdentity:
    name: str | None = None
    author: str | None = None
    version: str | None = None


@dataclass(frozen=True, slots=True)
class MultiPVOption:
    name: str
    default: int
    minimum: int
    maximum: int

    def select(self, requested: int) -> int:
        return max(1, self.minimum, min(requested, self.maximum, MAX_SEARCH_CANDIDATES))


class BestMoveKind(Enum):
    MOVE = "move"
    RESIGN = "resign"
    WIN = "win"
    INVALID = "invalid"


@dataclass(frozen=True)
class BestMoveResponse:
    kind: BestMoveKind
    move: Move | None = None


class ScoreKind(Enum):
    CP = "cp"
    MATE = "mate"
    NONE = "none"


class ScoreBound(Enum):
    EXACT = "exact"
    LOWER = "lowerbound"
    UPPER = "upperbound"


@dataclass(frozen=True, slots=True)
class RawSearchScore:
    kind: ScoreKind
    token: str | None
    bound: ScoreBound = ScoreBound.EXACT


@dataclass(frozen=True, slots=True)
class ExperimentalWDLSource:
    manifest_sha256: str
    accuracy: str


class WDLKind(str, Enum):
    UNCLASSIFIED = "unclassified"
    EXPERIMENTAL = "experimental"
    OFFICIAL = "official"
    DECISIVE = "decisive"


@dataclass(frozen=True, slots=True)
class WinDrawLoss:
    version: str
    model_id: str
    phase: str
    win: int
    draw: int
    loss: int
    experimental: ExperimentalWDLSource | None = None

    @property
    def kind(self) -> WDLKind:
        if self.is_decisive:
            return WDLKind.DECISIVE
        return WDLKind.EXPERIMENTAL if self.experimental is not None else WDLKind.UNCLASSIFIED

    @property
    def is_decisive(self) -> bool:
        return self.model_id == "decisive-v1"


@dataclass(frozen=True, slots=True)
class SearchProgress:
    depth: int | None = None
    seldepth: int | None = None
    nodes: int | None = None
    nps: int | None = None
    time_ms: int | None = None
    hashfull: int | None = None
    cpuload: int | None = None
    tbhits: int | None = None
    currmove: str | None = None
    currmovenumber: int | None = None


@dataclass(frozen=True, slots=True)
class USISearchInfo:
    raw_text: str
    rank: int
    progress: SearchProgress
    score: RawSearchScore | None = None
    pv: tuple[str, ...] | None = None
    pv_truncated: bool = False
    message: str | None = None
    wdl: WinDrawLoss | None = None


_INFO_NUMBERS = {
    "depth": "depth",
    "seldepth": "seldepth",
    "nodes": "nodes",
    "nps": "nps",
    "time": "time_ms",
    "hashfull": "hashfull",
    "cpuload": "cpuload",
    "tbhits": "tbhits",
    "currmovenumber": "currmovenumber",
}
_INFO_TAILS = {"pv", "string", "refutation", "currline"}
_INFO_FIELDS = _INFO_NUMBERS.keys() | _INFO_TAILS | {"score", "multipv", "currmove", "rrwdl"}
_SCORE_BOUNDS = {bound.value: bound for bound in (ScoreBound.LOWER, ScoreBound.UPPER)}
_WDL_MODEL_ID = re.compile(WDL_MODEL_ID_PATTERN)
_WDL_PHASES = {"placement", "match"}


def _info_integer(token: str, *, signed: bool = False) -> int | None:
    digits = token[1:] if signed and token.startswith(("+", "-")) else token
    if not 1 <= len(digits) <= 19 or not digits.isascii() or not digits.isdecimal():
        return None
    value = int(token)
    return value if abs(value) <= _MAX_INFO_INTEGER else None


def _info_score(kind: str, token: str, bound: ScoreBound) -> RawSearchScore | None:
    if kind == "none" and not token and bound is ScoreBound.EXACT:
        return RawSearchScore(ScoreKind.NONE, None)
    if kind == "mate" and token in ("+", "-"):
        return RawSearchScore(ScoreKind.MATE, token, bound)
    if kind in ("cp", "mate") and _info_integer(token, signed=True) is not None:
        return RawSearchScore(ScoreKind(kind), token, bound)
    return None


def _wdl_end(tokens: list[str], start: int) -> int:
    for index in range(start, len(tokens)):
        if tokens[index] not in _INFO_FIELDS:
            continue
        if index == start + 1 and index + 1 < len(tokens):
            # A recognized phase disambiguates a MODEL_ID that is also a USI field name.
            if tokens[index + 1] in _WDL_PHASES:
                continue
            # If the phase is malformed, a second pv in the expected position can still delimit the PV.
            pv = start + 6
            if (tokens[index] == "pv" and pv < len(tokens) and tokens[pv] == "pv"
                    and _INFO_FIELDS.isdisjoint(tokens[index + 1:pv])):
                continue
        return index
    return len(tokens)


def _info_wdl(tokens: list[str]) -> WinDrawLoss | None:
    if len(tokens) != 6:
        return None
    version, model_id, phase, *values = tokens
    if version != "v1" or _WDL_MODEL_ID.fullmatch(model_id) is None or phase not in _WDL_PHASES:
        return None
    win, draw, loss = map(_info_integer, values)
    if (win is None or draw is None or loss is None or max(win, draw, loss) > 1000
            or win + draw + loss != 1000):
        return None
    return WinDrawLoss(version, model_id, phase, win, draw, loss)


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
    def parse_identity(text: str) -> tuple[str, str] | None:
        match = re.fullmatch(r"(name|author|version)(?:[ \t]+(.*))?", text)
        if match is None:
            return None
        field, value = match[1], match[2] or ""
        # Identifiers are display text. Discard malformed decoding and path-like
        # values rather than recording the engine executable or its environment.
        if re.search(r"[\x00-\x1f\x7f-\x9f\ufffd]|[A-Za-z]:[\\/]|\\\\|(?:^|\s)/\S", value):
            return None
        return field, value

    @staticmethod
    def parse_multipv_option(text: str) -> MultiPVOption | None:
        match = re.fullmatch(
            r"name (MultiPV) type spin default ([+-]?[0-9]{1,19}) min ([+-]?[0-9]{1,19}) max ([+-]?[0-9]{1,19})",
            " ".join(text.split()), re.IGNORECASE | re.ASCII,
        )
        if match is None:
            return None
        name = match[1]
        default, minimum, maximum = map(int, match.groups()[1:])
        if (-_MAX_INFO_INTEGER <= minimum <= default <= maximum <= _MAX_INFO_INTEGER
                and minimum <= MAX_SEARCH_CANDIDATES and maximum >= 1):
            return MultiPVOption(name, default, minimum, maximum)
        return None

    @staticmethod
    def parse_wdl_option(text: str, name: str = WDL_OPTION_NAME) -> bool:
        return text.split() == ["name", name, "type", "check", "default", "false"]

    @staticmethod
    def parse_info(text: str) -> USISearchInfo | None:
        """Parse an info body. Ambiguous fields never fall back to candidate 1."""
        if len(text) > MAX_SEARCH_INFO_BYTES or "\r" in text or "\n" in text:
            return None
        if not text.isascii() and len(text.encode("utf-8", errors="replace")) > MAX_SEARCH_INFO_BYTES:
            return None
        tokens = text.split()
        if not tokens:
            return None

        rank = 1
        score = pv = message = wdl = None
        pv_truncated = False
        progress: dict[str, int | str] = {}
        seen: set[str] = set()
        index = 0

        def take_argument() -> str:
            nonlocal index
            if index == len(tokens) or tokens[index] in _INFO_FIELDS:
                return ""
            argument = tokens[index]
            index += 1
            return argument

        while index < len(tokens):
            name = tokens[index]
            index += 1
            if name == "rrwdl":
                end = _wdl_end(tokens, index)
                wdl = (_info_wdl(tokens[index:end])
                       if name not in seen and end + 1 < len(tokens) and tokens[end] == "pv" else None)
                seen.add(name)
                index = end
                continue
            if name not in _INFO_FIELDS or name in seen:
                return None
            seen.add(name)

            if name in _INFO_TAILS:
                # These fields own the tail. A field name in a PV makes the
                # boundary ambiguous, so don't attribute that row to any rank.
                if name == "pv":
                    pv_tokens = tokens[index:]
                    if not _INFO_FIELDS.isdisjoint(pv_tokens):
                        if "rrwdl" not in pv_tokens:
                            return None
                        boundary = tokens.index("rrwdl", index)
                        end = boundary
                        while end < len(tokens) and tokens[end] == "rrwdl":
                            end = _wdl_end(tokens, end + 1)
                        pv_tokens = tokens[index:boundary]
                        if end != len(tokens) or not _INFO_FIELDS.isdisjoint(pv_tokens):
                            return None
                        wdl = None
                    pv = tuple(pv_tokens[:MAX_PV_MOVES])
                    pv_truncated = len(pv_tokens) > MAX_PV_MOVES
                elif name == "string":
                    message = " ".join(tokens[index:])
                break
            if name == "score":
                kind = take_argument()
                token = "" if kind == "none" else take_argument()
                bound = ScoreBound.EXACT
                if index < len(tokens) and tokens[index] in _SCORE_BOUNDS:
                    bound = _SCORE_BOUNDS[tokens[index]]
                    index += 1
                score = _info_score(kind, token, bound)
                continue

            token = take_argument()
            if name == "currmove":
                if token:
                    progress[name] = token
                continue
            number = _info_integer(token)
            if name == "multipv":
                if number is None or not 1 <= number <= MAX_SEARCH_CANDIDATES:
                    return None
                rank = number
            elif number is not None:
                progress[_INFO_NUMBERS[name]] = number

        return USISearchInfo(text, rank, SearchProgress(**progress), score, pv, pv_truncated, message, wdl)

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
