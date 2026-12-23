"""Render and publish a 66 shogi KI2 from a committed capture or a load result."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from source.core.position import Position
from source.kifu.file_identity import OverwriteTarget, inspect_target, matches_digest
from source.kifu.ki2_diagnostics import (
    Ki2Annotation, Ki2AnnotationSection, Ki2ErrorKind, Ki2Location, Ki2ReadCancelled,
    Ki2ReadError, Ki2SaveError, Ki2SaveErrorKind, Ki2Warning,
)
from source.kifu.ki2_metadata import (
    METADATA_VERSION, PLACEMENT_METADATA_VERSION, format_metadata, metadata_payload, parse_metadata,
)
from source.kifu.ki2_reader import Ki2FileSource, Ki2LoadResult, _recorded_result, _verify_position, start_replay
from source.kifu.ki2_syntax import (
    BAD_CONTROL, MAX_FILE_BYTES, MAX_PLIES, METADATA_HEADER, _HORIZONTAL,
    format_headers, format_result_line, parse_document,
)
from source.kifu.live_record import CapturedGameRecord, CapturedPlacementRecord
from source.kifu.model import GameRecord, PlacementOnlyRecord, RecordedResult, RecordState
from source.kifu.notation import Ki2NoLegalMoveError, Ki2NotationError, format_move
from source.kifu.placement_file import PLACEMENT_SUFFIX, PlacementLoadResult, encode_placement_file, parse_placement_file


SaveSource = CapturedGameRecord | CapturedPlacementRecord | Ki2LoadResult | PlacementLoadResult
PLACEMENT_OMISSION = "placement"


class Ki2OutputFormat(StrEnum):
    ENRICHED = "enriched"
    BASIC = "basic"

    @property
    def suffix(self) -> str:
        return ".ki2"


class PlacementOutputFormat(StrEnum):
    JSON = "placement"

    @property
    def suffix(self) -> str:
        return PLACEMENT_SUFFIX


SaveFormat = Ki2OutputFormat | PlacementOutputFormat


def _annotation_fits(source: Ki2LoadResult, note: Ki2Annotation) -> bool:
    anchor = note.anchor
    if anchor is None or "\n" in note.text or BAD_CONTROL.search(note.text):
        return False
    if anchor.section is Ki2AnnotationSection.HEADER:
        return anchor.after_header is None or anchor.after_header in source.header_order
    if anchor.section is Ki2AnnotationSection.MOVES:
        return anchor.after_ply is not None and 1 <= anchor.after_ply <= source.record.plies
    return anchor.section is Ki2AnnotationSection.RESULT and format_result_line(source.record) is not None


@dataclass(frozen=True, slots=True)
class Ki2SavePlan:
    source: SaveSource
    destination: Path
    format: SaveFormat = Ki2OutputFormat.ENRICHED
    overwrite: bool = False
    overwrite_target: OverwriteTarget | None = field(default=None, kw_only=True)
    omissions: tuple[str, ...] = field(init=False)
    _kept_annotations: tuple[Ki2Annotation, ...] = field(init=False, repr=False)
    _restricted: bool = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.source, (CapturedGameRecord, CapturedPlacementRecord, Ki2LoadResult, PlacementLoadResult)):
            raise Ki2SaveError(Ki2SaveErrorKind.RECORD, "plan", "対局からの取得結果または棋譜の読込結果を指定してください。")
        if not isinstance(self.format, (Ki2OutputFormat, PlacementOutputFormat)) or type(self.overwrite) is not bool:
            raise Ki2SaveError(Ki2SaveErrorKind.DESTINATION, "plan", "保存形式または上書き設定が不正です。")
        if self.overwrite_target is not None and (
            not self.overwrite or not isinstance(self.overwrite_target, OverwriteTarget)
        ):
            raise Ki2SaveError(Ki2SaveErrorKind.DESTINATION, "plan", "上書き承認の対象が不正です。")
        if not isinstance(self.source.record, (GameRecord, PlacementOnlyRecord)):
            raise Ki2SaveError(Ki2SaveErrorKind.RECORD, "plan", "棋譜データが不正です。")
        placement_only = isinstance(self.source.record, PlacementOnlyRecord)
        if placement_only != (self.format is PlacementOutputFormat.JSON):
            raise Ki2SaveError(Ki2SaveErrorKind.RESAVE_RESTRICTED, "plan", "棋譜のフェーズと保存形式が一致しません。")
        try:
            path = Path(self.destination).absolute()
        except (OSError, TypeError, ValueError) as exc:
            raise Ki2SaveError(Ki2SaveErrorKind.DESTINATION, "plan", "出力先が不正です。") from exc
        if path.suffix.casefold() != self.format.suffix or "\0" in str(path) or (os.name == "nt" and ":" in path.name):
            raise Ki2SaveError(Ki2SaveErrorKind.DESTINATION, "plan", f"出力先には {self.format.suffix} ファイルを指定してください。",
                               destination=path)
        object.__setattr__(self, "destination", path)

        kept = []
        omissions = []
        if isinstance(self.source, Ki2LoadResult):
            omissions.extend(f"metadata:{reason.value}" for reason in self.source.resave_restrictions)
            for note in self.source.annotations:
                if _annotation_fits(self.source, note):
                    kept.append(note)
                else:
                    omissions.append(f"annotation:line:{note.location.line}")
        restricted = bool(omissions)
        if self.format is Ki2OutputFormat.BASIC:
            for key, value in metadata_payload(self.source.record).items():
                if key == "players":
                    omissions.extend(f"players.{side}.{item}" for side, player in value.items() for item in player)
                elif key == "result":
                    omissions.extend(f"result.{item}" for item in value)
                elif key == "extras":
                    phase_search = value.get("phase_search", {})
                    if "placement_record" in value or "prescribed_opening" in phase_search:
                        omissions.append(PLACEMENT_OMISSION)
                    # Basic format omits phase-specific conditions under the existing search/placement scopes.
                    omissions.extend(f"players.{side}.search" for side in ("black", "white") if side in phase_search)
                elif key != "plies":
                    omissions.append(key)
        object.__setattr__(self, "_restricted", restricted)
        object.__setattr__(self, "_kept_annotations", tuple(kept))
        object.__setattr__(self, "omissions", tuple(omissions))

    def approve_omissions(self) -> Ki2OmissionApproval:
        """Call only after confirming the omissions for this particular plan."""
        return Ki2OmissionApproval(self)

    @property
    def requires_basic_copy(self) -> bool:
        return self._restricted

    @property
    def requires_new_destination(self) -> bool:
        return self._restricted or PLACEMENT_OMISSION in self.omissions


@dataclass(frozen=True, slots=True)
class Ki2OmissionApproval:
    plan: Ki2SavePlan = field(repr=False)


@dataclass(frozen=True, slots=True)
class Ki2SaveResult:
    destination: Path
    byte_count: int
    omissions: tuple[str, ...]
    source_warnings: tuple[Ki2Warning, ...] = ()
    cleanup_warning: str | None = None


def _error(
    plan: Ki2SavePlan, kind: Ki2SaveErrorKind, stage: str, detail: str, *,
    field: str | None = None, location: Ki2Location = Ki2Location(), basic_available: bool = False,
) -> Ki2SaveError:
    return Ki2SaveError(kind, stage, detail, field=field, location=location,
                        destination=plan.destination, basic_available=basic_available)


def _check_plan(plan: Ki2SavePlan, approval: Ki2OmissionApproval | None) -> None:
    if not isinstance(plan, Ki2SavePlan):
        raise Ki2SaveError(Ki2SaveErrorKind.RECORD, "plan", "KI2の保存計画を指定してください。")
    if plan._restricted and (plan.format is not Ki2OutputFormat.BASIC or plan.overwrite
                             or plan.source.file_source is None):
        raise _error(plan, Ki2SaveErrorKind.RESAVE_RESTRICTED, "plan",
                     "再保存が制限されています。出典が分かる棋譜から新規ファイルへ基本KI2で出力してください。")
    if plan.requires_new_destination and plan.overwrite:
        raise _error(plan, Ki2SaveErrorKind.RESAVE_RESTRICTED, "plan",
                     "配置手順を省略する場合は、基本KI2を別の新規ファイルへ保存してください。")
    if plan.omissions and (not isinstance(approval, Ki2OmissionApproval) or approval.plan is not plan):
        detail = ("この保存計画では配置手順の省略が承認されていません。" if PLACEMENT_OMISSION in plan.omissions
                  else "この保存計画の情報省略が承認されていません。")
        raise _error(plan, Ki2SaveErrorKind.OMISSIONS_UNAPPROVED, "plan", detail)


def _check_cancel(plan: Ki2SavePlan, cancelled: Callable[[], bool] | None, *, ply: int | None = None) -> None:
    if cancelled is not None and cancelled():
        raise _error(plan, Ki2SaveErrorKind.CANCELLED, "cancel", "棋譜の保存を取り消しました。",
                     location=Ki2Location(ply=ply))


def _encode_roundtrip(plan: Ki2SavePlan, text: str, *, field: str | None = None) -> bytes:
    try:
        data = text.encode("cp932", errors="strict")
    except UnicodeEncodeError as exc:
        raise _error(plan, Ki2SaveErrorKind.ENCODE, "encode", "CP932で表現できない文字があります。",
                     field=field) from exc
    if data.decode("cp932", errors="strict") != text:
        raise _error(plan, Ki2SaveErrorKind.ENCODE, "encode", "CP932への変換で元の文字が変わります。", field=field)
    return data


def _check_headers(plan: Ki2SavePlan, record: GameRecord) -> None:
    stamp = record.started_at
    if stamp is not None and (stamp.microsecond or stamp.tzinfo is not None):
        raise _error(plan, Ki2SaveErrorKind.HEADER, "headers", "開始日時はタイムゾーンなしの秒精度が必要です。",
                     field="開始日時")
    for field, value in (("先手", record.black.name), ("後手", record.white.name)):
        if value is None:
            continue
        if "\n" in value or BAD_CONTROL.search(value) or value != value.strip(_HORIZONTAL):
            raise _error(plan, Ki2SaveErrorKind.HEADER, "headers", "改行・制御文字・前後の空白を氏名に保存できません。",
                         field=field)
        _encode_roundtrip(plan, value, field=field)


def _render_moves(
    plan: Ki2SavePlan, position: Position, cancelled: Callable[[], bool] | None,
) -> tuple[str, ...]:
    tokens = []
    previous = None
    for ply, move in enumerate(plan.source.record.moves, 1):
        _check_cancel(plan, cancelled, ply=ply)
        location = Ki2Location(ply=ply, token=move.to_usi())
        try:
            token = format_move(position, move, previous)
        except Ki2NoLegalMoveError as exc:
            raise _error(plan, Ki2SaveErrorKind.ILLEGAL_MOVE, "replay", str(exc), location=location) from exc
        except Ki2NotationError as exc:
            raise _error(plan, Ki2SaveErrorKind.NOTATION, "replay", str(exc), location=location) from exc
        if not position.do_move(move):
            raise _error(plan, Ki2SaveErrorKind.ILLEGAL_MOVE, "replay", "表記した手を適用できません。", location=location)
        tokens.append(token)
        previous = move.to_square
    return tuple(tokens)


def _compose_text(
    plan: Ki2SavePlan, headers: dict[str, tuple[str, ...]], tokens: tuple[str, ...], metadata_line: str | None,
) -> str:
    source = plan.source
    ordered = source.header_order if isinstance(source, Ki2LoadResult) else ()
    header_notes = defaultdict(list)
    move_notes = defaultdict(list)
    result_notes = []
    for note in plan._kept_annotations:
        anchor = note.anchor
        if anchor.section is Ki2AnnotationSection.HEADER:
            header_notes[anchor.after_header].append(note.text)
        elif anchor.section is Ki2AnnotationSection.MOVES:
            move_notes[anchor.after_ply].append(note.text)
        else:
            result_notes.append(note.text)
    fields = headers | {METADATA_HEADER: (metadata_line,) if metadata_line is not None else ()}
    lines = list(header_notes[None])
    for label in dict.fromkeys((*ordered, *fields)):
        lines.extend(fields.get(label, ()))
        lines.extend(header_notes.get(label, ()))
    row = []
    for ply, token in enumerate(tokens, 1):
        row.append(token)
        if len(row) == 6 or ply in move_notes or ply == len(tokens):
            lines.append(" ".join(row))
            lines.extend(move_notes.get(ply, ()))
            row.clear()
    if result := format_result_line(source.record):
        lines.append(result)
    lines.extend(result_notes)
    return "\r\n".join(lines) + "\r\n"


def _encode_and_validate(
    plan: Ki2SavePlan, text: str, tokens: tuple[str, ...], enriched: bool,
    cancelled: Callable[[], bool] | None,
) -> bytes:
    if len(text) > MAX_FILE_BYTES:
        raise _error(plan, Ki2SaveErrorKind.LIMIT, "encode", "KI2のファイルサイズが上限を超えています。",
                     field="file_size")
    payload = _encode_roundtrip(plan, text)
    if len(payload) > MAX_FILE_BYTES:
        raise _error(plan, Ki2SaveErrorKind.LIMIT, "encode", "KI2のファイルサイズが上限を超えています。",
                     field="file_size")
    try:
        document = parse_document(text, plan.destination.name, cancelled)
        metadata = parse_metadata(document.metadata, plan.destination.name)
        result, _ = _recorded_result(document, metadata, plan.destination.name)
    except Ki2ReadCancelled as exc:
        raise _error(plan, Ki2SaveErrorKind.CANCELLED, "cancel", "棋譜の保存を取り消しました。",
                     location=exc.location) from exc
    except Ki2ReadError as exc:
        kind = Ki2SaveErrorKind.RECORD
        if exc.kind in (Ki2ErrorKind.METADATA_SIZE, Ki2ErrorKind.METADATA_DEPTH):
            kind = Ki2SaveErrorKind.LIMIT
        elif exc.kind in (Ki2ErrorKind.METADATA, Ki2ErrorKind.UNSUPPORTED_METADATA_FIELD):
            kind = Ki2SaveErrorKind.METADATA
        elif exc.kind is Ki2ErrorKind.RESULT:
            kind = Ki2SaveErrorKind.RESULT
        raise _error(plan, kind, "validate", exc.detail, field=exc.kind.value, location=exc.location) from exc

    record = plan.source.record
    expected = record.result
    if not enriched:
        state = RecordState.UNKNOWN if expected.state is RecordState.IN_PROGRESS else expected.state
        expected = RecordedResult(state, expected.outcome)
    if (result != expected or tuple(move.token for move in document.moves) != tokens
            or document.black_name != record.black.name or document.white_name != record.white.name
            or document.started_at != record.started_at
            or tuple((a.kind, a.text) for a in document.annotations)
            != tuple((a.kind, a.text) for a in plan._kept_annotations)):
        raise _error(plan, Ki2SaveErrorKind.RECORD, "validate", "再解釈したKI2の内容が書き出し元と一致しません。")
    if enriched and (metadata.plies != record.plies or metadata.placement != record.placement
                     or (metadata.black.kind, metadata.black.engine, metadata.black.search)
                     != (record.black.kind, record.black.engine, record.black.search)
                     or (metadata.white.kind, metadata.white.engine, metadata.white.search)
                     != (record.white.kind, record.white.engine, record.white.search)
                     or (record.metadata is not None and metadata.settings != record.metadata)):
        raise _error(plan, Ki2SaveErrorKind.METADATA, "validate", "再解釈した追加情報が書き出し元と一致しません。")
    return payload


def render_ki2(
    plan: Ki2SavePlan, *, approval: Ki2OmissionApproval | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> bytes:
    """Build complete KI2 bytes without opening the output file."""
    _check_plan(plan, approval)
    _check_cancel(plan, cancelled)
    source = plan.source
    record = source.record
    if plan.format is PlacementOutputFormat.JSON:
        return _render_placement(plan, cancelled)
    if record.plies > MAX_PLIES:
        raise _error(plan, Ki2SaveErrorKind.LIMIT, "replay", f"棋譜は最大{MAX_PLIES}手です。", field="plies")
    _check_headers(plan, record)
    try:
        position = start_replay(record.initial_position, plan.destination.name, Ki2Location())
    except (Ki2ReadError, ValueError) as exc:
        raise _error(plan, Ki2SaveErrorKind.RECORD, "replay", str(exc), field="initial_position") from exc
    headers = format_headers(record, position)
    tokens = _render_moves(plan, position, cancelled)
    _check_cancel(plan, cancelled)
    expected_key = source.position_key if isinstance(source, CapturedGameRecord) else source.facts.final_position_key
    if position.repetition_key() != expected_key:
        raise _error(plan, Ki2SaveErrorKind.FINAL_POSITION, "replay", "再構築した最終局面が取得時の局面と異なります。")
    try:
        _verify_position(position, record.result, plan.destination.name, Ki2Location())
    except (Ki2ReadError, ValueError) as exc:
        raise _error(plan, Ki2SaveErrorKind.RESULT, "replay", str(exc)) from exc

    enriched = plan.format is Ki2OutputFormat.ENRICHED
    line = None
    if enriched:
        try:
            version = PLACEMENT_METADATA_VERSION if record.placement is not None else METADATA_VERSION
            line = format_metadata(metadata_payload(record), version=version)
        except (TypeError, ValueError) as exc:
            raise _error(plan, Ki2SaveErrorKind.METADATA, "metadata", "追加情報をJSONに変換できません。") from exc
    text = _compose_text(plan, headers, tokens, line)
    try:
        data = _encode_and_validate(plan, text, tokens, enriched, cancelled)
    except Ki2SaveError as exc:
        if not enriched or exc.kind is not Ki2SaveErrorKind.LIMIT:
            raise
        try:
            basic = _compose_text(plan, headers, tokens, None)
            _encode_and_validate(plan, basic, tokens, False, cancelled)
        except Ki2SaveError as alternative:
            if alternative.kind is Ki2SaveErrorKind.CANCELLED:
                raise
            raise exc from alternative
        diag = exc.diagnostic
        raise _error(plan, diag.kind, diag.stage, diag.detail, field=diag.field,
                     location=diag.location, basic_available=True) from exc
    _check_cancel(plan, cancelled)
    return data


def _render_placement(plan: Ki2SavePlan, cancelled: Callable[[], bool] | None) -> bytes:
    source = plan.source
    try:
        data = encode_placement_file(source.record)
        decoded = parse_placement_file(data, source_name=plan.destination.name, cancelled=cancelled)
    except Ki2ReadCancelled as exc:
        raise _error(plan, Ki2SaveErrorKind.CANCELLED, "cancel", "棋譜の保存を取り消しました。") from exc
    except Ki2ReadError as exc:
        kind = Ki2SaveErrorKind.LIMIT if exc.kind in (Ki2ErrorKind.FILE_SIZE, Ki2ErrorKind.METADATA_DEPTH) else Ki2SaveErrorKind.RECORD
        raise _error(plan, kind, "validate", exc.detail, location=exc.location) from exc
    except UnicodeEncodeError as exc:
        raise _error(plan, Ki2SaveErrorKind.ENCODE, "encode", "UTF-8に変換できない文字があります。") from exc
    if decoded.record != source.record or decoded.position_key != source.position_key:
        raise _error(plan, Ki2SaveErrorKind.FINAL_POSITION, "validate", "配置棋譜が取得時の記録または局面と異なります。")
    return data


def is_same_source(origin: Ki2FileSource, target: Path) -> bool:
    target_paths = (target, target.resolve())
    path_keys = {os.path.normcase(os.path.normpath(p)) for p in (origin.path, origin.resolved) if p is not None}
    if any(os.path.normcase(os.path.normpath(p)) in path_keys for p in target_paths):
        return True
    try:
        stat = target.stat()
    except FileNotFoundError:
        return False
    if not origin.file_id[1] or not stat.st_ino:
        raise OSError("ファイルIDを確認できません。")
    return (stat.st_dev, stat.st_ino) == origin.file_id


def _check_restricted_destination(plan: Ki2SavePlan) -> None:
    origin = plan.source.file_source if isinstance(plan.source, (Ki2LoadResult, PlacementLoadResult)) else None
    if not plan.requires_new_destination or origin is None:
        return
    try:
        same = is_same_source(origin, plan.destination)
    except (OSError, RuntimeError) as exc:
        raise _error(plan, Ki2SaveErrorKind.DESTINATION, "publish", "入力元と出力先の同一性を確認できません。") from exc
    if same:
        raise _error(plan, Ki2SaveErrorKind.SAME_SOURCE, "publish", "読み込んだファイルと同じ出力先です。")


def check_overwrite_target(plan: Ki2SavePlan) -> None:
    """Verify an explicit approval before rendering and again immediately before publication."""
    expected = plan.overwrite_target
    if expected is None:
        return
    path = plan.destination
    try:
        actual = inspect_target(path)
    except (OSError, RuntimeError) as exc:
        raise _error(plan, Ki2SaveErrorKind.DESTINATION_CHANGED, "publish",
                     "上書き対象を確認できません。保存先を選び直してください。") from exc
    if actual != expected:
        raise _error(plan, Ki2SaveErrorKind.DESTINATION_CHANGED, "publish",
                     "上書き対象が変更・交換・削除されました。保存先を選び直してください。")
    origin = plan.source.file_source if isinstance(plan.source, (Ki2LoadResult, PlacementLoadResult)) else None
    if origin is None:
        return
    try:
        if not is_same_source(origin, path):
            return
        if (origin.version == expected.version and origin.digest is not None
                and matches_digest(path, expected.version, origin.digest)):
            return
    except (OSError, RuntimeError) as exc:
        raise _error(plan, Ki2SaveErrorKind.SOURCE_CHANGED, "publish",
                     "読み込み元の状態を確認できません。別名で保存してください。") from exc
    raise _error(plan, Ki2SaveErrorKind.SOURCE_CHANGED, "publish",
                 "読み込み後に元ファイルが変更されたか、変更の有無を確認できません。別名で保存してください。")


def _publish(
    plan: Ki2SavePlan, data: bytes, cancelled: Callable[[], bool] | None,
) -> str | None:
    destination = plan.destination
    try:
        stream = NamedTemporaryFile(mode="wb", dir=destination.parent, prefix=".roku-ki2-", suffix=".tmp", delete=False)
    except OSError as exc:
        raise _error(plan, Ki2SaveErrorKind.TEMP_CREATE, "write", "保存先に一時ファイルを作成できません。") from exc
    temporary = Path(stream.name)
    published = False
    failure = None
    cleanup_warning = None
    try:
        try:
            with stream:
                if stream.write(data) != len(data):
                    raise OSError("short write")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise _error(plan, Ki2SaveErrorKind.WRITE, "write", "一時ファイルへの書き込みを完了できません。") from exc
        _check_restricted_destination(plan)
        check_overwrite_target(plan)
        _check_cancel(plan, cancelled)
        try:
            if plan.overwrite:
                os.replace(temporary, destination)
            elif os.name == "nt":
                os.rename(temporary, destination)
            else:
                os.link(temporary, destination)
        except FileExistsError as exc:
            raise _error(plan, Ki2SaveErrorKind.FILE_EXISTS, "publish", "出力先が既に存在します。") from exc
        except OSError as exc:
            raise _error(plan, Ki2SaveErrorKind.PUBLISH, "publish", "出力先へ棋譜を公開できません。") from exc
        published = True
    except Exception as exc:
        failure = exc
        raise
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as exc:
            cleanup_warning = "棋譜の一時ファイルを回収できませんでした。"
            if failure is not None:
                failure.add_note(f"{cleanup_warning} {exc}")
            elif not published:
                raise
    return cleanup_warning


def save_ki2(
    plan: Ki2SavePlan, *, approval: Ki2OmissionApproval | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Ki2SaveResult:
    """Validate a plan, then publish complete bytes as a single file operation."""
    _check_plan(plan, approval)
    _check_cancel(plan, cancelled)
    _check_restricted_destination(plan)
    check_overwrite_target(plan)
    data = render_ki2(plan, approval=approval, cancelled=cancelled)
    cleanup_warning = _publish(plan, data, cancelled)
    warnings = plan.source.warnings if isinstance(plan.source, Ki2LoadResult) else ()
    return Ki2SaveResult(plan.destination, len(data), plan.omissions, warnings, cleanup_warning)


def save_ki2_unique(
    source: CapturedGameRecord | CapturedPlacementRecord, destinations: Iterable[Path], mode: SaveFormat, *,
    approved_omissions: tuple[str, ...], cancelled: Callable[[], bool] | None = None,
) -> Ki2SaveResult:
    """Publish a committed capture to the first available new name."""
    if not isinstance(source, (CapturedGameRecord, CapturedPlacementRecord)):
        raise Ki2SaveError(Ki2SaveErrorKind.RECORD, "plan", "自動保存には確定した対局の棋譜が必要です。")
    data = None
    collision = None
    for destination in destinations:
        plan = Ki2SavePlan(source, destination, mode)
        approval = None
        if plan.omissions and set(plan.omissions).issubset(approved_omissions):
            approval = plan.approve_omissions()
        _check_plan(plan, approval)
        _check_cancel(plan, cancelled)
        if data is None:
            data = render_ki2(plan, approval=approval, cancelled=cancelled)
        try:
            cleanup_warning = _publish(plan, data, cancelled)
        except Ki2SaveError as exc:
            if exc.kind is not Ki2SaveErrorKind.FILE_EXISTS:
                raise
            if getattr(exc, "__notes__", ()):
                # Report a failed cleanup instead of accumulating temporary files.
                raise
            collision = exc.diagnostic
        else:
            return Ki2SaveResult(plan.destination, len(data), plan.omissions, cleanup_warning=cleanup_warning)
    if collision is not None:
        raise Ki2SaveError(Ki2SaveErrorKind.FILE_EXISTS, "publish", "空いている自動保存用のファイル名がありません。",
                           destination=collision.destination)
    raise Ki2SaveError(Ki2SaveErrorKind.DESTINATION, "plan", "自動保存の出力先が指定されていません。")
