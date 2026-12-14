"""The basic 66 shogi KI2 document grammar, independent of move legality."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
import re
import unicodedata
from typing import TYPE_CHECKING

from source.core import rules
from source.kifu.ki2_diagnostics import (
    Ki2Annotation, Ki2AnnotationAnchor, Ki2AnnotationKind, Ki2AnnotationSection,
    Ki2ErrorKind, Ki2Location, Ki2ReadError, check_cancel,
)
from source.kifu.ki2_metadata import METADATA_PREFIX
from source.kifu.model import RecordOutcome, RecordState

if TYPE_CHECKING:
    from source.core.position import Position
    from source.kifu.model import GameRecord


MAX_FILE_BYTES = 1 << 20
MAX_PLIES = 5_000

_HORIZONTAL = " \t　"
BAD_CONTROL = re.compile(r"\r(?!\n)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_FILES = "654321"
_RANKS = "一二三四五六"
_BORDER = "+" + "-" * 18 + "+"
_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_FULLWIDTH_DIGITS = str.maketrans("0123456789", "０１２３４５６７８９")
_HAND_PIECES = dict(zip("歩香桂銀金角飛", "PLNSGBR", strict=True))
_BOARD_PIECES = _HAND_PIECES | {
    "玉": "K", "王": "K", "と": "+P", "杏": "+L", "圭": "+N", "全": "+S",
    "馬": "+B", "龍": "+R", "竜": "+R",
}
_BOARD_SYMBOLS = {piece: symbol for symbol, piece in _BOARD_PIECES.items() if symbol not in ("王", "竜")}
_KANJI_COUNTS = {value: index for index, value in enumerate(
    ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"), 1,
)}
_HAND_ENTRY = re.compile(r"([歩香桂銀金角飛])([一二三四五六七八九十]{1,2}|[0-9０-９]{1,2})?")
_HEADER = re.compile(r"([^：: \t　]+)[：:][ \t　]*(.*)")
_HEADERS = {"開始日時", "先手", "後手", "先手の持駒", "後手の持駒"}
_DATE = re.compile(r"[0-9]{4}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")
_MOVE_START = re.compile("[▲△]")
_METADATA_START = re.compile(rf"{re.escape(METADATA_PREFIX)}(?:[ \t]|$)")
_RESERVED_COMMENT = re.compile(r"\*RokuRokuGUI(?:[.\s:=]|$)", re.IGNORECASE)
_COMMENT_LABELS = frozenset({"備考", "コメント", "メモ", "comment", "note", "annotation"})
_MAY_AFFECT_PLAY = re.compile(
    r"盤|局面|手番|着手|手順|成り|手合|駒落|配置|駒種|駒台|持ち?駒|ルール|規則|変則|終局条件|手数(?:制限|上限)|"
    r"sfen|startpos|position|moves?|board|hands?|handicap|promotion|turn|rules?|variant|phase|setup|side.to.move",
    re.IGNORECASE,
)
_RESULTS = {
    "先手の勝ち": (RecordState.FINISHED, RecordOutcome.BLACK_WIN),
    "後手の勝ち": (RecordState.FINISHED, RecordOutcome.WHITE_WIN),
    "引き分け": (RecordState.FINISHED, RecordOutcome.DRAW),
    "中断": (RecordState.INTERRUPTED, None),
    "勝敗なし": (RecordState.FINISHED, RecordOutcome.NO_OUTCOME),
}
_FOOTER = re.compile(r"まで([0-9]{1,4})手で(.+)")
_RESULT_LABELS = {result: label for label, result in _RESULTS.items()}
BOARD_HEADER = "盤面図"
TURN_HEADER = "手番"
PROMOTION_HEADER = "成り段"
METADATA_HEADER = "RokuRokuGUI.Metadata"


@dataclass(frozen=True, slots=True)
class DeclaredResult:
    plies: int
    state: RecordState
    outcome: RecordOutcome | None
    location: Ki2Location


@dataclass(slots=True)
class ParsedKi2:
    board: dict[str, str | None]
    hands: dict[str, dict[str, int]]
    side_to_move: str
    promotion_ranks: int
    board_location: Ki2Location
    started_at: datetime | None
    black_name: str | None
    white_name: str | None
    moves: list[Ki2Location]
    result: DeclaredResult | None
    metadata: Ki2Annotation | None
    annotations: list[Ki2Annotation]
    header_order: list[str]


def _lines(text: str) -> Iterator[tuple[int, str]]:
    start = 0
    for number, match in enumerate(re.finditer("\n", text), 1):
        yield number, text[start:match.start()].removesuffix("\r")
        start = match.end()
    if start < len(text):
        yield text.count("\n") + 1, text[start:]


def _location(number: int, line: str) -> Ki2Location:
    content = line.lstrip(_HORIZONTAL)
    return Ki2Location(number, len(line) - len(content) + 1, token=content[:160])


def text_location(text: str, offset: int) -> Ki2Location:
    return Ki2Location(text.count("\n", 0, offset) + 1, offset - text.rfind("\n", 0, offset),
                       token=text[offset:offset + 1])


def _error(kind: Ki2ErrorKind, detail: str, source_name: str | None, location: Ki2Location) -> Ki2ReadError:
    return Ki2ReadError(kind, detail, source_name=source_name, location=location)


def _read_board(
    lines: Iterator[tuple[int, str]], source_name: str | None, board_location: Ki2Location,
) -> dict[str, str | None]:
    board: dict[str, str | None] = {}
    for offset, rank in enumerate(" abcdef ", 1):
        row = next(lines, None)
        if row is None:
            location = Ki2Location(board_location.line + offset, 1)
            raise _error(Ki2ErrorKind.POSITION, "盤面図の途中でファイルが終わりました。", source_name, location)
        number, line = row
        location = _location(number, line)
        content = line.strip(_HORIZONTAL)
        if rank == " ":
            if content != _BORDER:
                raise _error(Ki2ErrorKind.POSITION, "盤面図の罫線が不正です。", source_name, location)
            continue
        if len(content) != 15 or not content.startswith("|") or content[-2:] != "|" + _RANKS[offset - 2]:
            raise _error(Ki2ErrorKind.POSITION, "盤面図は指定の段の6マスが必要です。", source_name, location)
        for index, file in enumerate(_FILES):
            owner, symbol = content[1 + 2 * index:3 + 2 * index]
            piece = _BOARD_PIECES.get(symbol)
            if owner == " " and symbol == "・":
                board[file + rank] = None
            elif owner in (" ", "v") and piece is not None:
                board[file + rank] = piece.lower() if owner == "v" else piece
            else:
                cell = Ki2Location(number, location.column + 1 + 2 * index, token=owner + symbol)
                raise _error(Ki2ErrorKind.POSITION, "盤面図の駒または所属が不正です。", source_name, cell)
    return board


def _read_hand(value: str, source_name: str | None, location: Ki2Location) -> dict[str, int]:
    if value == "なし":
        return {}
    hand = {}
    for entry in value.split():
        match = _HAND_ENTRY.fullmatch(entry)
        if match is None:
            raise _error(Ki2ErrorKind.POSITION, "持駒の表記が不正です。", source_name, location)
        symbol, raw_count = match.groups()
        count = 1
        if raw_count is not None:
            number = raw_count.translate(_DIGITS)
            count = int(number) if number.isascii() and number.isdecimal() else _KANJI_COUNTS.get(raw_count, 0)
        piece = _HAND_PIECES[symbol]
        if not 1 <= count <= 12 or piece in hand:
            raise _error(Ki2ErrorKind.POSITION, "持駒の枚数が不正か、同じ駒種が重複しています。", source_name, location)
        hand[piece] = count
    if not hand:
        raise _error(Ki2ErrorKind.POSITION, "持駒がない場合は「なし」と書いてください。", source_name, location)
    return hand


def _add_moves(
    line: str, location: Ki2Location, moves: list[Ki2Location], source_name: str | None,
) -> None:
    markers = iter(_MOVE_START.finditer(line))
    start = next(markers).start()
    for end in (match.start() for match in markers):
        _add_move(line[start:end], start, location, moves, source_name)
        start = end
    _add_move(line[start:], start, location, moves, source_name)


def _add_move(
    text: str, start: int, location: Ki2Location, moves: list[Ki2Location], source_name: str | None,
) -> None:
    ply = len(moves) + 1
    token = Ki2Location(location.line, location.column + start, ply, text.rstrip(_HORIZONTAL))
    if ply > MAX_PLIES:
        raise _error(Ki2ErrorKind.MOVE_LIMIT, f"棋譜は最大{MAX_PLIES}手です。", source_name, token)
    moves.append(token)


def _read_result(content: str, source_name: str | None, location: Ki2Location) -> DeclaredResult:
    match = _FOOTER.fullmatch(content)
    if match is None or match[2] not in _RESULTS:
        raise _error(Ki2ErrorKind.RESULT, "終局手数または終局結果の表記が不正です。", source_name, location)
    state, outcome = _RESULTS[match[2]]
    return DeclaredResult(int(match[1]), state, outcome, location)


def _require_new(
    key: str, seen: set[str], source_name: str | None, location: Ki2Location,
) -> None:
    if key in seen:
        raise _error(Ki2ErrorKind.DUPLICATE_FIELD, f"「{key}」が重複しています。", source_name, location)
    seen.add(key)


def _header_anchor(order: list[str]) -> Ki2AnnotationAnchor:
    return Ki2AnnotationAnchor(Ki2AnnotationSection.HEADER, after_header=order[-1] if order else None)


def parse_document(
    text: str, source_name: str | None, cancelled: Callable[[], bool] | None,
) -> ParsedKi2:
    invalid = BAD_CONTROL.search(text)
    if invalid is not None:
        raise Ki2ReadError(Ki2ErrorKind.SYNTAX, "制御文字または単独のCRが含まれています。",
                           source_name=source_name, location=text_location(text, invalid.start()))
    if not text.strip():
        raise Ki2ReadError(Ki2ErrorKind.EMPTY, "空の棋譜です。", source_name=source_name)
    return _parse_document(text, source_name, cancelled)


def _parse_document(
    text: str, source_name: str | None, cancelled: Callable[[], bool] | None,
) -> ParsedKi2:
    lines = _lines(text)
    seen: set[str] = set()
    values: dict[str, str] = {}
    hands: dict[str, dict[str, int]] = {}
    board = None
    board_location = None
    turn = None
    promotion_ranks = None
    started_at = None
    moves: list[Ki2Location] = []
    result = None
    metadata = None
    annotations: list[Ki2Annotation] = []
    header_order: list[str] = []
    for number, raw in lines:
        content = raw.strip(_HORIZONTAL)
        if not content:
            continue
        location = _location(number, raw)
        check_cancel(cancelled, source_name, location)
        in_header = not moves and result is None
        if content.startswith(("▲", "△")):
            if result is not None:
                raise _error(Ki2ErrorKind.RESULT, "終局結果の後に着手があります。", source_name,
                             Ki2Location(number, location.column, len(moves) + 1, location.token))
            _add_moves(content, location, moves, source_name)
            continue
        if content.startswith("まで"):
            _require_new("終局結果", seen, source_name, location)
            result = _read_result(content, source_name, location)
            continue
        if _RESERVED_COMMENT.match(content):
            if not _METADATA_START.match(content):
                raise _error(Ki2ErrorKind.UNSUPPORTED_DIRECTIVE, "未対応のRokuRokuGUI指示です。", source_name, location)
            _require_new(METADATA_HEADER, seen, source_name, location)
            if not in_header:
                raise _error(Ki2ErrorKind.METADATA, "追加情報はヘッダーに記録してください。", source_name, location)
            metadata = Ki2Annotation(raw, location, Ki2AnnotationKind.METADATA)
            header_order.append(METADATA_HEADER)
            continue
        if content.startswith("*成り段"):
            _require_new(PROMOTION_HEADER, seen, source_name, location)
            if not in_header or content != "*成り段=2":
                raise _error(Ki2ErrorKind.POSITION, "ヘッダーの成り段には2を指定してください。", source_name, location)
            promotion_ranks = 2
            header_order.append(PROMOTION_HEADER)
            continue
        if content.startswith(("*", "#")):
            comment = unicodedata.normalize("NFKC", content[1:]).strip()
            directive = re.match(r"([^=:]*)([=:])", comment)
            if directive is not None:
                key = directive[1].strip().casefold()
                if key not in _COMMENT_LABELS and (
                    _MAY_AFFECT_PLAY.search(key) or (directive[2] == "=" and re.fullmatch(r"[\w.-]+", key))
                ):
                    raise _error(Ki2ErrorKind.UNSUPPORTED_DIRECTIVE, "未対応の棋譜指示です。", source_name, location)
            if result is not None:
                anchor = Ki2AnnotationAnchor(Ki2AnnotationSection.RESULT)
            elif moves:
                anchor = Ki2AnnotationAnchor(Ki2AnnotationSection.MOVES, after_ply=len(moves))
            else:
                anchor = _header_anchor(header_order)
            annotations.append(Ki2Annotation(raw, location, Ki2AnnotationKind.COMMENT, anchor))
            continue
        if not in_header:
            raise _error(Ki2ErrorKind.SYNTAX, "着手列または終局結果の後に未解釈の行があります。", source_name, location)
        if content in ("先手番", "後手番"):
            _require_new(TURN_HEADER, seen, source_name, location)
            turn = "black" if content == "先手番" else "white"
            header_order.append(TURN_HEADER)
            continue
        if re.fullmatch(r"[1-9１-９ \t　]+", content):
            _require_new(BOARD_HEADER, seen, source_name, location)
            if "".join(content.translate(_DIGITS).split()) != _FILES:
                raise _error(Ki2ErrorKind.POSITION, "盤面図の筋は6から1の順に記載してください。", source_name, location)
            board_location = location
            board = _read_board(lines, source_name, location)
            header_order.append(BOARD_HEADER)
            continue
        if content.startswith(("|", "+")):
            raise _error(Ki2ErrorKind.POSITION, "盤面図に余分な行があるか、筋の見出しがありません。", source_name, location)
        field = _HEADER.fullmatch(content)
        if field is None:
            raise _error(Ki2ErrorKind.SYNTAX, "未解釈のヘッダーまたは着手行です。", source_name, location)
        key, value = field.groups()
        if key not in _HEADERS:
            if _MAY_AFFECT_PLAY.search(unicodedata.normalize("NFKC", key)):
                raise _error(Ki2ErrorKind.UNSUPPORTED_DIRECTIVE, "未対応の棋譜ヘッダーです。", source_name, location)
            annotations.append(Ki2Annotation(raw, location, Ki2AnnotationKind.HEADER, _header_anchor(header_order)))
            continue
        _require_new(key, seen, source_name, location)
        header_order.append(key)
        if key == "開始日時":
            try:
                if _DATE.fullmatch(value) is None:
                    raise ValueError("date format")
                started_at = datetime.strptime(value, "%Y/%m/%d %H:%M:%S")
            except ValueError as exc:
                raise _error(Ki2ErrorKind.SYNTAX, "開始日時が不正です。", source_name, location) from exc
        elif key in ("先手の持駒", "後手の持駒"):
            hands["black" if key == "先手の持駒" else "white"] = _read_hand(value, source_name, location)
        else:
            values[key] = value

    required = (BOARD_HEADER, "先手の持駒", "後手の持駒", TURN_HEADER, PROMOTION_HEADER)
    missing = [key for key in required if key not in seen]
    if missing:
        raise _error(Ki2ErrorKind.MISSING_FIELD, f"必須項目がありません（{'、'.join(missing)}）。",
                     source_name, Ki2Location())
    assert board is not None and board_location is not None and turn is not None and promotion_ranks is not None
    return ParsedKi2(board, hands, turn, promotion_ranks, board_location, started_at,
                      values.get("先手"), values.get("後手"), moves, result, metadata, annotations, header_order)


def _format_hand(position: Position, side: str) -> str:
    hand = position.hands[side]
    pieces = []
    for symbol, piece in _HAND_PIECES.items():
        count = hand.get(piece, 0)
        if count:
            pieces.append(symbol + (str(count) if count > 1 else ""))
    return "　".join(pieces) or "なし"


def _format_board(position: Position) -> tuple[str, ...]:
    rows = ["  " + " ".join(_FILES.translate(_FULLWIDTH_DIGITS)), _BORDER]
    for rank, label in zip("abcdef", _RANKS, strict=True):
        cells = []
        for file in _FILES:
            piece = position.board[file + rank]
            if piece is None:
                cells.append(" ・")
                continue
            owner = "v" if rules.get_piece_side(piece) == "white" else " "
            code = ("+" if rules.is_promoted(piece) else "") + rules.get_base_piece(piece)
            cells.append(owner + _BOARD_SYMBOLS[code])
        rows.append("|" + "".join(cells) + "|" + label)
    return (*rows, _BORDER)


def format_headers(record: GameRecord, position: Position) -> dict[str, tuple[str, ...]]:
    headers = {}
    if (date := record.started_at) is not None:
        text = f"{date.year:04d}/{date.month:02d}/{date.day:02d} {date.hour:02d}:{date.minute:02d}:{date.second:02d}"
        headers["開始日時"] = (f"開始日時：{text}",)
    for label, player in (("先手", record.black), ("後手", record.white)):
        if player.name is not None:
            headers[label] = (f"{label}：{player.name}",)
    headers["後手の持駒"] = (f"後手の持駒：{_format_hand(position, 'white')}",)
    headers[BOARD_HEADER] = _format_board(position)
    headers["先手の持駒"] = (f"先手の持駒：{_format_hand(position, 'black')}",)
    headers[PROMOTION_HEADER] = (f"*成り段={record.initial_position.promotion_ranks}",)
    headers[TURN_HEADER] = ("先手番" if position.side_to_move == "black" else "後手番",)
    return headers


def format_result_line(record: GameRecord) -> str | None:
    label = _RESULT_LABELS.get((record.result.state, record.result.outcome))
    return f"まで{record.plies}手で{label}" if label is not None else None
