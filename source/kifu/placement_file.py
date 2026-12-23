"""Read and write the UTF-8 document for an unfinished placement phase."""

from collections.abc import Callable
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
import json
from pathlib import Path

from source.core.position import PositionKey
from source.kifu.ki2_diagnostics import Ki2ErrorKind, Ki2ReadError, check_cancel
from source.kifu.ki2_metadata import (
    _RESULT_CONVERTERS, _SETTINGS_FIELDS, _DepthLimit, _UnsupportedField, _check_annotation_content,
    _decode_json_object, _decode_model, _decode_placement, _decode_settings, _encode_fields,
    _object, _only_fields, _phase_search_payload, _placement_payload, _player,
)
from source.kifu.ki2_reader import Ki2FileSource, read_kifu_file
from source.kifu.model import PlacementOnlyRecord, RecordedPlayer, RecordedResult


PLACEMENT_SUFFIX = ".rrkifu"
PLACEMENT_FORMAT = "RokuRokuGUI.PlacementRecord"
PLACEMENT_FILE_VERSION = 1
PHASE_SEARCH_FILE_VERSION = 2
MAX_PLACEMENT_FILE_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class PlacementLoadResult:
    record: PlacementOnlyRecord
    position_key: PositionKey
    file_source: Ki2FileSource | None = field(default=None, repr=False, compare=False)


def load_placement_file(
    path: str | Path, *, cancelled: Callable[[], bool] | None = None,
) -> PlacementLoadResult:
    file = Path(path)
    data, origin = read_kifu_file(file, PLACEMENT_SUFFIX, MAX_PLACEMENT_FILE_BYTES, cancelled=cancelled)
    return replace(parse_placement_file(data, source_name=file.name, cancelled=cancelled), file_source=origin)


def parse_placement_file(
    data: bytes | bytearray, *, source_name: str | None = None, cancelled: Callable[[], bool] | None = None,
) -> PlacementLoadResult:
    check_cancel(cancelled, source_name)
    if len(data) > MAX_PLACEMENT_FILE_BYTES:
        raise Ki2ReadError(Ki2ErrorKind.FILE_SIZE, f"配置棋譜は最大{MAX_PLACEMENT_FILE_BYTES}バイトです。",
                           source_name=source_name)
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise Ki2ReadError(Ki2ErrorKind.DECODE, "UTF-8として読み取れないバイトがあります。",
                           source_name=source_name, byte_offset=exc.start) from exc
    if text.startswith("\ufeff"):
        raise Ki2ReadError(Ki2ErrorKind.DECODE, "配置棋譜はBOMなしのUTF-8で指定してください。",
                           source_name=source_name, byte_offset=0)
    try:
        document = _decode_json_object(text, "配置棋譜")
        record = _decode_record(document, source_name)
    except Ki2ReadError:
        raise
    except _DepthLimit as exc:
        raise Ki2ReadError(Ki2ErrorKind.METADATA_DEPTH, str(exc), source_name=source_name) from exc
    except _UnsupportedField as exc:
        raise Ki2ReadError(Ki2ErrorKind.UNSUPPORTED_METADATA_FIELD, str(exc), source_name=source_name) from exc
    except (ValueError, TypeError) as exc:
        raise Ki2ReadError(Ki2ErrorKind.METADATA, str(exc), source_name=source_name) from exc
    check_cancel(cancelled, source_name)
    return PlacementLoadResult(record, record.placement.to_position().repetition_key())


def _decode_record(document: dict[str, object], source_name: str | None) -> PlacementOnlyRecord:
    if document.get("format") != PLACEMENT_FORMAT:
        raise ValueError("配置棋譜の形式識別子が不正です。")
    version = document.get("version")
    if type(version) is not int:
        raise ValueError("配置棋譜のバージョンには整数が必要です。")
    if version not in (PLACEMENT_FILE_VERSION, PHASE_SEARCH_FILE_VERSION):
        raise Ki2ReadError(Ki2ErrorKind.UNSUPPORTED_METADATA_VERSION, f"配置棋譜v{version}には対応していません。",
                           source_name=source_name)
    _only_fields(document, ("format", "version", "placement_record", "players", "started_at", "result", "metadata"),
                 "配置棋譜")
    _check_annotation_content(document)
    players = _object(document.get("players"), "players")
    _only_fields(players, ("black", "white"), "players")
    raw_date = document.get("started_at")
    started_at = None
    if raw_date is not None:
        if type(raw_date) is not str:
            raise ValueError("開始日時の型が不正です。")
        started_at = datetime.fromisoformat(raw_date)
        if started_at.isoformat() != raw_date:
            raise ValueError("開始日時にはISO 8601の日時が必要です。")
    raw_metadata = document.get("metadata")
    phase_search = None
    if raw_metadata is not None:
        raw_metadata = _object(raw_metadata, "metadata")
        allowed = (*_SETTINGS_FIELDS, "phase_search") if version == PHASE_SEARCH_FILE_VERSION else _SETTINGS_FIELDS
        _only_fields(raw_metadata, allowed, "metadata")
        phase_search = raw_metadata.get("phase_search")
    if version == PHASE_SEARCH_FILE_VERSION and phase_search is None:
        raise ValueError("配置棋譜v2にはフェーズ別探索条件が必要です。")
    return PlacementOnlyRecord(
        _decode_placement(document.get("placement_record"), complete=False),
        black=_player(players.get("black"), include_name=True),
        white=_player(players.get("white"), include_name=True),
        started_at=started_at,
        result=_decode_model(RecordedResult, document.get("result"), converters=_RESULT_CONVERTERS, required=("state",)),
        metadata=_decode_settings(raw_metadata, phase_search=phase_search) if raw_metadata is not None else None,
    )


def encode_placement_file(record: PlacementOnlyRecord) -> bytes:
    player_fields = tuple(field.name for field in fields(RecordedPlayer))
    result_fields = tuple(field.name for field in fields(RecordedResult))
    document = {
        "format": PLACEMENT_FORMAT,
        "version": PLACEMENT_FILE_VERSION,
        "placement_record": _placement_payload(record.placement),
        "players": {"black": _encode_fields(record.black, player_fields),
                    "white": _encode_fields(record.white, player_fields)},
        "result": _encode_fields(record.result, result_fields),
    }
    if record.started_at is not None:
        document["started_at"] = record.started_at.isoformat()
    if record.metadata is not None:
        document["metadata"] = _encode_fields(record.metadata, _SETTINGS_FIELDS)
        if record.metadata.phase_search is not None:
            document["version"] = PHASE_SEARCH_FILE_VERSION
            document["metadata"]["phase_search"] = _phase_search_payload(record.metadata.phase_search)
    return (json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8", errors="strict")
