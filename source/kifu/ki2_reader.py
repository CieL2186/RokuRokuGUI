"""Read and verify a 66 shogi KI2 document independently of live matches."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
import os
from pathlib import Path

from source.core.impasse import ImpassePoints, score_impasse
from source.core.position import Position, PositionKey
from source.kifu.file_identity import FileVersion
from source.kifu.ki2_diagnostics import (
    Ki2Annotation, Ki2ErrorKind, Ki2Location, Ki2ReadError, Ki2Warning, check_cancel,
)
from source.kifu.ki2_metadata import (
    METADATA_VERSION, PLACEMENT_METADATA_VERSION, ParsedMetadata, ResaveRestriction, parse_metadata,
)
from source.kifu.ki2_syntax import MAX_FILE_BYTES, ParsedKi2, parse_document, text_location
from source.kifu.model import GameRecord, InitialPosition, RecordedEndReason, RecordedResult, RecordOutcome, RecordState
from source.kifu.notation import (
    Ki2AmbiguousMoveError, Ki2NoLegalMoveError, Ki2SyntaxError, parse_move_token, resolve_move,
)


_READ_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class ReplayFacts:
    final_position_key: PositionKey
    checkmate_winner: RecordOutcome | None
    stalemate: bool
    impasse_points: ImpassePoints | None


@dataclass(frozen=True, slots=True)
class Ki2FileSource:
    path: Path
    resolved: Path | None
    file_id: tuple[int, int]
    version: FileVersion | None = None
    digest: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Ki2LoadResult:
    record: GameRecord
    facts: ReplayFacts
    warnings: tuple[Ki2Warning, ...]
    annotations: tuple[Ki2Annotation, ...]
    metadata_source: Ki2Annotation | None
    metadata_version: int | None
    resave_restrictions: tuple[ResaveRestriction, ...]
    header_order: tuple[str, ...] = ()
    file_source: Ki2FileSource | None = field(default=None, repr=False, compare=False)

    @property
    def can_resave(self) -> bool:
        return not self.resave_restrictions


def _file_size_error(source_name: str | None) -> Ki2ReadError:
    return Ki2ReadError(Ki2ErrorKind.FILE_SIZE, f"棋譜は最大{MAX_FILE_BYTES}バイトです。", source_name=source_name)


def load_ki2(path: str | Path, *, cancelled: Callable[[], bool] | None = None) -> Ki2LoadResult:
    file = Path(path)
    name = file.name
    data, file_source = read_kifu_file(file, ".ki2", MAX_FILE_BYTES, cancelled=cancelled)
    try:
        text = data.decode("cp932", errors="strict")
    except UnicodeDecodeError as exc:
        line_start = data.rfind(b"\n", 0, exc.start) + 1
        column = len(data[line_start:exc.start].decode("cp932")) + 1
        raise Ki2ReadError(Ki2ErrorKind.DECODE, "CP932として読み取れないバイトがあります。",
                           source_name=name, location=Ki2Location(data.count(b"\n", 0, exc.start) + 1, column),
                           byte_offset=exc.start) from exc
    return replace(_parse(text, name, cancelled), file_source=file_source)


def read_kifu_file(
    file: Path, suffix: str, max_bytes: int, *, cancelled: Callable[[], bool] | None = None,
) -> tuple[bytearray, Ki2FileSource]:
    name = file.name
    check_cancel(cancelled, name)
    if file.suffix.casefold() != suffix:
        raise Ki2ReadError(Ki2ErrorKind.EXTENSION, f"拡張子が {suffix} の棋譜を指定してください。", source_name=name)
    if "\0" in str(file):
        raise Ki2ReadError(Ki2ErrorKind.IO, "棋譜のファイル名が不正です。", source_name=name)
    data = bytearray()
    try:
        with file.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            source_path = file.absolute()
            try:
                resolved_path = source_path.resolve(strict=True)
            except (OSError, RuntimeError):
                resolved_path = None
            version = FileVersion.from_stat(stat)
            while True:
                chunk = stream.read(min(_READ_CHUNK_BYTES, max_bytes + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise Ki2ReadError(Ki2ErrorKind.FILE_SIZE, f"棋譜は最大{max_bytes}バイトです。", source_name=name)
                check_cancel(cancelled, name)
            stable = (version.size == len(data) and version == FileVersion.from_stat(os.fstat(stream.fileno())))
            file_source = Ki2FileSource(
                source_path, resolved_path, version.file_id,
                version if stable else None, sha256(data).digest() if stable else None,
            )
    except OSError as exc:
        raise Ki2ReadError(Ki2ErrorKind.IO, f"棋譜ファイルを読み込めません（{exc}）。", source_name=name) from exc
    return data, file_source


def parse_ki2(
    text: str, *, source_name: str | None = None, cancelled: Callable[[], bool] | None = None,
) -> Ki2LoadResult:
    check_cancel(cancelled, source_name)
    if len(text) > MAX_FILE_BYTES:
        raise _file_size_error(source_name)
    try:
        size = len(text.encode("cp932", errors="strict"))
    except UnicodeEncodeError as exc:
        raise Ki2ReadError(Ki2ErrorKind.ENCODE, "CP932で表現できない文字があります。", source_name=source_name,
                           location=text_location(text, exc.start)) from exc
    if size > MAX_FILE_BYTES:
        raise _file_size_error(source_name)
    return _parse(text, source_name, cancelled)


def _parse(text: str, source_name: str | None, cancelled: Callable[[], bool] | None) -> Ki2LoadResult:
    check_cancel(cancelled, source_name)
    parsed = parse_document(text, source_name, cancelled)
    check_cancel(cancelled, source_name)
    metadata = parse_metadata(parsed.metadata, source_name)
    result, result_location = _recorded_result(parsed, metadata, source_name)
    try:
        initial = InitialPosition.from_state(
            parsed.board, parsed.hands, parsed.side_to_move, promotion_ranks=parsed.promotion_ranks,
        )
    except ValueError as exc:
        raise Ki2ReadError(Ki2ErrorKind.POSITION, str(exc), source_name=source_name,
                           location=parsed.board_location) from exc

    position = start_replay(initial, source_name, parsed.board_location)
    _replay(position, parsed.moves, source_name, cancelled)
    facts = _verify_position(position, result, source_name, result_location)
    check_cancel(cancelled, source_name)
    try:
        record = GameRecord(
            initial, tuple(position.get_move_history()),
            black=replace(metadata.black, name=parsed.black_name),
            white=replace(metadata.white, name=parsed.white_name),
            started_at=parsed.started_at,
            result=result,
            metadata=metadata.settings,
            placement=metadata.placement,
        )
    except ValueError as exc:
        raise Ki2ReadError(Ki2ErrorKind.POSITION, str(exc), source_name=source_name,
                           location=parsed.metadata.location if parsed.metadata else parsed.board_location) from exc
    return Ki2LoadResult(record, facts, metadata.warnings, tuple(parsed.annotations), parsed.metadata,
                         metadata.version, metadata.resave_restrictions, tuple(parsed.header_order))


def start_replay(initial: InitialPosition, source_name: str | None, location: Ki2Location) -> Position:
    position = initial.to_position(keep_undo=False)
    non_mover = "white" if position.side_to_move == "black" else "black"
    if position.is_in_check(non_mover):
        raise Ki2ReadError(Ki2ErrorKind.POSITION, "初期局面で手番でない側の玉が王手されています。",
                           source_name=source_name, location=location)
    return position


def _recorded_result(
    parsed: ParsedKi2, metadata: ParsedMetadata, source_name: str | None,
) -> tuple[RecordedResult, Ki2Location]:
    footer = parsed.result
    metadata_location = parsed.metadata.location if parsed.metadata is not None else Ki2Location()
    if footer is not None and footer.plies != len(parsed.moves):
        raise Ki2ReadError(Ki2ErrorKind.RESULT, "末尾の手数と着手数が一致しません。",
                           source_name=source_name, location=footer.location)
    if metadata.plies is not None and metadata.plies != len(parsed.moves):
        raise Ki2ReadError(Ki2ErrorKind.RESULT, "追加情報のpliesと着手数が一致しません。",
                           source_name=source_name, location=metadata_location)
    annotated = metadata.result
    if footer is not None and (
        (annotated.state is not None and annotated.state != footer.state)
        or (annotated.outcome is not None and annotated.outcome != footer.outcome)
    ):
        raise Ki2ReadError(Ki2ErrorKind.RESULT, "末尾と追加情報で対局状態または勝敗が矛盾しています。",
                           source_name=source_name, location=metadata_location)
    state = footer.state if footer is not None else RecordState.UNKNOWN
    outcome = footer.outcome if footer is not None else None
    location = footer.location if footer is not None else metadata_location
    if metadata.version not in (METADATA_VERSION, PLACEMENT_METADATA_VERSION):
        return RecordedResult(state, outcome), location
    try:
        result = RecordedResult(
            state=annotated.state if annotated.state is not None else state,
            outcome=annotated.outcome if annotated.outcome is not None else outcome,
            reason=annotated.reason, adjudication=annotated.adjudication, impasse=annotated.impasse,
        )
    except ValueError as exc:
        raise Ki2ReadError(Ki2ErrorKind.RESULT, str(exc), source_name=source_name, location=metadata_location) from exc
    if annotated.reason is not None or annotated.impasse is not None:
        location = metadata_location
    return result, location


def _replay(
    position: Position, moves: list[Ki2Location], source_name: str | None,
    cancelled: Callable[[], bool] | None,
) -> None:
    previous = None
    for location in moves:
        check_cancel(cancelled, source_name, location)
        try:
            token = parse_move_token(location.token)
        except Ki2SyntaxError as exc:
            raise Ki2ReadError(Ki2ErrorKind.SYNTAX, str(exc), source_name=source_name, location=location) from exc
        if token.side != position.get_side_to_move():
            raise Ki2ReadError(Ki2ErrorKind.TURN, "指し手の先後が手番と一致しません。",
                               source_name=source_name, location=location)
        try:
            move = resolve_move(position, token, previous)
        except Ki2SyntaxError as exc:
            raise Ki2ReadError(Ki2ErrorKind.SYNTAX, str(exc), source_name=source_name, location=location) from exc
        except Ki2AmbiguousMoveError as exc:
            raise Ki2ReadError(Ki2ErrorKind.AMBIGUOUS_MOVE, str(exc), source_name=source_name, location=location) from exc
        except Ki2NoLegalMoveError as exc:
            if position.get_game_result() is not None:
                raise Ki2ReadError(Ki2ErrorKind.MOVE_AFTER_MATE, "詰みの後に着手があります。",
                                   source_name=source_name, location=location) from exc
            raise Ki2ReadError(Ki2ErrorKind.NO_LEGAL_MOVE, str(exc), source_name=source_name, location=location) from exc
        if not position.do_move(move):
            raise Ki2ReadError(Ki2ErrorKind.NO_LEGAL_MOVE, "特定した着手を局面に適用できません。",
                               source_name=source_name, location=location)
        previous = move.to_square


def _verify_position(
    position: Position, result: RecordedResult, source_name: str | None, location: Ki2Location,
) -> ReplayFacts:
    winner = position.get_game_result()
    mate = RecordOutcome(winner) if winner is not None else None
    if (result.reason == RecordedEndReason.CHECKMATE and mate is None) or (
        mate is not None and result.state != RecordState.UNKNOWN and result.outcome != mate
    ):
        raise Ki2ReadError(Ki2ErrorKind.RESULT, "記録された結果と最終局面の詰みが一致しません。",
                           source_name=source_name, location=location)
    points = None
    score = result.impasse
    if score is not None and (score.black_points is not None or score.white_points is not None):
        points = score_impasse(position)
        if ((score.black_points is not None and points.black != score.black_points)
                or (score.white_points is not None and points.white != score.white_points)):
            raise Ki2ReadError(Ki2ErrorKind.RESULT, "持将棋の記録点数と最終局面の得点が一致しません。",
                               source_name=source_name, location=location)
    return ReplayFacts(position.repetition_key(), mate, mate is None and position.is_stalemate(), points)
