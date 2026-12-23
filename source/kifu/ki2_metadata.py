"""Read the versioned, annotation-only extension to the basic KI2 document."""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from enum import Enum, StrEnum
import json
import math
import re
import unicodedata

from source.engine.search_limits import SearchMode, SearchSettings
from source.kifu.ki2_diagnostics import Ki2Annotation, Ki2ErrorKind, Ki2ReadError, Ki2Warning
from source.kifu.model import (
    KI2_METADATA_VERSION, PLACEMENT_PLIES, ClockMode, ClockSampleKind, EngineIdentity, GameRecord,
    ImpasseScore, PlacementHistory, PlacementMove, PlayerKind, RecordMetadata,
    RecordedAdjudication, RecordedClockSettings, RecordedClockSnapshot, RecordedEndReason,
    RecordedEndSettings, RecordedPhaseSearch, RecordedPlayer, RecordedSearchPhases, RecordOutcome, RecordState, SeatTimes,
)


METADATA_PREFIX = "*RokuRokuGUI.Metadata"
METADATA_VERSION = KI2_METADATA_VERSION
PLACEMENT_METADATA_VERSION = 2
METADATA_SCOPE = "annotations"
MAX_METADATA_BYTES = 16 * 1024  # CP932 bytes of the entire comment line, excluding CRLF/LF.
MAX_JSON_DEPTH = 8  # The root object counts as one level. Every object or array adds one.

_ENVELOPE = re.compile(rf"{re.escape(METADATA_PREFIX)}[ \t]+v=([1-9][0-9]*)[ \t]+scope=([a-z-]+)[ \t]+(.*)")
_DOCUMENTARY_SECTIONS = frozenset({
    "result", "players", "clock_settings", "clock_snapshot", "end_settings", "extras",
})
_PLAYER_FIELDS = ("kind", "engine", "search")
_OPERATIONAL_KEYS = frozenset({
    "applyrules", "board", "boardsize", "boardsnapshot", "color", "handicap", "hands", "initialboard",
    "initialhands", "initialposition", "initialstate", "move", "movelist", "moves", "movetokens", "phase",
    "pieces", "plysequence", "position", "positioncommand", "promotionranks", "promotionzone", "rules",
    "ruleset", "setup", "sfen", "side", "sidetomove", "start", "startpos", "startposition", "startside",
    "startingposition", "turn", "variant",
    "盤面", "盤面図", "局面", "手順", "着手", "成り段", "ルール", "手番",
})


class ResaveRestriction(StrEnum):
    UNKNOWN_METADATA_VERSION = "unknown_metadata_version"
    UNKNOWN_METADATA_EXTRAS = "unknown_metadata_extras"


@dataclass(frozen=True, slots=True)
class ResultAnnotations:
    state: RecordState | None = None
    outcome: RecordOutcome | None = None
    reason: RecordedEndReason | None = None
    adjudication: RecordedAdjudication | None = None
    impasse: ImpasseScore | None = None


@dataclass(frozen=True, slots=True)
class ParsedMetadata:
    version: int | None = None
    plies: int | None = None
    result: ResultAnnotations = ResultAnnotations()
    black: RecordedPlayer = RecordedPlayer()
    white: RecordedPlayer = RecordedPlayer()
    settings: RecordMetadata | None = None
    placement: PlacementHistory | None = None
    warnings: tuple[Ki2Warning, ...] = ()
    resave_restrictions: tuple[ResaveRestriction, ...] = ()


class _UnsupportedField(ValueError):
    pass


class _DepthLimit(ValueError):
    pass


def _check_depth(payload: str) -> None:
    # Check before calling the JSON decoder. Brackets inside strings are text.
    pending = []
    in_string = escaped = False
    for char in payload:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            pending.append("}" if char == "{" else "]")
            if len(pending) > MAX_JSON_DEPTH:
                raise _DepthLimit(f"追加情報のJSONは最大{MAX_JSON_DEPTH}段です。")
        elif char in "}]":
            if not pending or pending.pop() != char:
                raise ValueError("JSONの括弧が対応していません。")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSONのキー {key!r} が重複しています。")
        result[key] = value
    return result


def _finite_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("非有限の数値は記録できません。")
    return number


def _decode_json_object(payload: str, label: str) -> dict[str, object]:
    _check_depth(payload)
    return _object(json.loads(payload, object_pairs_hook=_unique_object,
                              parse_constant=_finite_float, parse_float=_finite_float), label)


def _check_annotation_content(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _check_annotation_content(key)
            plain = re.sub(r"[_\s.-]", "", unicodedata.normalize("NFKC", key).casefold())
            if plain in _OPERATIONAL_KEYS:
                raise _UnsupportedField(f"盤面・着手・適用ルールに関わる項目 {key!r} は指定できません。")
            _check_annotation_content(item)
    elif isinstance(value, list):
        for item in value:
            _check_annotation_content(item)
    elif isinstance(value, str) and re.search(r"[\ud800-\udfff]", value):
        raise ValueError("JSONに単独のサロゲートが含まれています。")


def _object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{label}はJSONオブジェクトで指定してください。")
    return value


def _only_fields(data: dict[str, object], allowed, label: str) -> None:
    unknown = data.keys() - set(allowed)
    if unknown:
        key = min(unknown)
        raise _UnsupportedField(f"{label}には未対応の項目 {key!r} があります。")


def _decode_model(model, raw, *, converters=None, required=()):
    data = _object(raw, model.__name__)
    _only_fields(data, (field.name for field in fields(model)), model.__name__)
    for key in required:
        if data.get(key) is None:
            raise ValueError(f"{model.__name__}.{key} が必要です。")
    converters = converters or {}
    return model(**{
        key: converters[key](value) if value is not None and key in converters else value
        for key, value in data.items()
    })


def _search_settings(raw: object) -> SearchSettings:
    return _decode_model(SearchSettings, raw, converters={"mode": SearchMode}, required=("mode",))


def _player(raw: object, *, include_name: bool = False) -> RecordedPlayer:
    data = _object(raw, "対局者の追加情報")
    _only_fields(data, (*_PLAYER_FIELDS, "name") if include_name else _PLAYER_FIELDS, "対局者の追加情報")
    return _decode_model(RecordedPlayer, data, converters={
        "kind": PlayerKind,
        "engine": lambda obj: _decode_model(EngineIdentity, obj),
        "search": _search_settings,
    })


_SETTINGS_FIELDS = ("clock_settings", "clock_snapshot", "end_settings")
_RESULT_CONVERTERS = {
    "state": RecordState, "outcome": RecordOutcome, "reason": RecordedEndReason,
    "adjudication": RecordedAdjudication, "impasse": lambda obj: _decode_model(ImpasseScore, obj),
}


def _decode_settings(data: dict[str, object], *, phase_search: object = None) -> RecordMetadata:
    settings = data.get("clock_settings")
    snapshot = data.get("clock_snapshot")
    end_settings = data.get("end_settings")

    def seat_times(value: object) -> SeatTimes:
        return _decode_model(SeatTimes, value)

    return RecordMetadata(
        clock_settings=_decode_model(RecordedClockSettings, settings, converters={
            "mode": ClockMode, "main": seat_times, "byoyomi": seat_times, "increment": seat_times,
        }) if settings is not None else None,
        clock_snapshot=_decode_model(RecordedClockSnapshot, snapshot, converters={
            "kind": ClockSampleKind, "committed": seat_times,
        }, required=("kind",)) if snapshot is not None else None,
        end_settings=_decode_model(RecordedEndSettings, end_settings, converters={
            "repetition_adjudication": RecordedAdjudication,
            "mutual_entry_adjudication": RecordedAdjudication,
        }) if end_settings is not None else None,
        phase_search=_decode_phase_search(phase_search) if phase_search is not None else None,
    )


def _known_metadata(data: dict[str, object], plies: int | None, version: int, *, phase_search: object) -> ParsedMetadata:
    result = data.get("result")
    players = data.get("players") or {}
    _only_fields(players, ("black", "white"), "players")

    return ParsedMetadata(
        version=version,
        plies=plies,
        result=_decode_model(ResultAnnotations, result, converters=_RESULT_CONVERTERS)
        if result is not None else ResultAnnotations(),
        black=_player(players["black"]) if players.get("black") is not None else RecordedPlayer(),
        white=_player(players["white"]) if players.get("white") is not None else RecordedPlayer(),
        settings=_decode_settings(data, phase_search=phase_search),
    )


def _metadata_value(value):
    if isinstance(value, Enum):
        return value.value
    if type(value) in (str, int, bool):
        return value
    return _encode_fields(value, (field.name for field in fields(value)))


def _encode_fields(model, names) -> dict[str, object]:
    return {name: _metadata_value(value) for name in names if (value := getattr(model, name)) is not None}


def _placement_payload(placement: PlacementHistory) -> dict[str, object]:
    return {
        "origin_id": placement.origin_id,
        "placements": [[move.side, move.piece, move.to_square] for move in placement.moves],
    }


def _decode_placement(raw: object, *, complete: bool) -> PlacementHistory:
    data = _object(raw, "配置履歴")
    _only_fields(data, ("origin_id", "placements"), "配置履歴")
    moves = data.get("placements")
    if (not isinstance(moves, list) or (len(moves) != PLACEMENT_PLIES if complete else len(moves) >= PLACEMENT_PLIES)
            or any(not isinstance(move, list) or len(move) != 3 for move in moves)):
        raise ValueError("配置履歴の手数または着手の形式が不正です。")
    return PlacementHistory(data.get("origin_id"), tuple(PlacementMove(*move) for move in moves))


def _phase_search_payload(search: RecordedPhaseSearch) -> dict[str, object]:
    result = _encode_fields(search, ("black", "white", "preset_id"))
    if search.prescribed_opening is not None:
        result["prescribed_opening"] = _placement_payload(search.prescribed_opening)
    return result


def _decode_phase_search(raw: object) -> RecordedPhaseSearch:
    def seat(settings: object) -> RecordedSearchPhases:
        return _decode_model(RecordedSearchPhases, settings, required=("placement", "match"),
                             converters={"placement": _search_settings, "match": _search_settings})

    return _decode_model(RecordedPhaseSearch, raw, converters={
        "black": seat, "white": seat,
        "prescribed_opening": lambda obj: _decode_placement(obj, complete=False),
    })


def metadata_payload(record: GameRecord) -> dict[str, object]:
    """Project the versioned fields. The basic part already carries names and the footer."""
    data = {"plies": record.plies}
    players = {side: values for side in ("black", "white")
               if (values := _encode_fields(getattr(record, side), _PLAYER_FIELDS))}
    if players:
        data["players"] = players
    result = record.result
    annotations = ResultAnnotations(
        state=result.state if result.state is RecordState.IN_PROGRESS else None,
        reason=result.reason, adjudication=result.adjudication, impasse=result.impasse,
    )
    if fields_data := _metadata_value(annotations):
        data["result"] = fields_data
    extras = {}
    if record.metadata is not None:
        data.update(_encode_fields(record.metadata, _SETTINGS_FIELDS))
        if record.metadata.phase_search is not None:
            extras["phase_search"] = _phase_search_payload(record.metadata.phase_search)
    if record.placement is not None:
        extras["placement_record"] = _placement_payload(record.placement)
    if extras:
        data["extras"] = extras
    return data


def format_metadata(data: dict[str, object], *, version: int = METADATA_VERSION) -> str:
    payload = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return f"{METADATA_PREFIX} v={version} scope={METADATA_SCOPE} {payload}"


def parse_metadata(annotation: Ki2Annotation | None, source_name: str | None) -> ParsedMetadata:
    if annotation is None:
        return ParsedMetadata()
    location = annotation.location
    if len(annotation.text.encode("cp932")) > MAX_METADATA_BYTES:
        raise Ki2ReadError(Ki2ErrorKind.METADATA_SIZE, f"追加情報は最大{MAX_METADATA_BYTES}バイトです。",
                           source_name=source_name, location=location)
    match = _ENVELOPE.fullmatch(annotation.text.strip(" \t　"))
    if match is None:
        raise Ki2ReadError(Ki2ErrorKind.METADATA, "追加情報の版・scope・JSONが必要です。",
                           source_name=source_name, location=location)
    version_text, scope, payload = match.groups()
    if scope != METADATA_SCOPE:
        raise Ki2ReadError(Ki2ErrorKind.UNSUPPORTED_DIRECTIVE, "盤面やルールへの影響を判定できないscopeです。",
                           source_name=source_name, location=location)
    try:
        version = int(version_text)
        data = _decode_json_object(payload, "追加情報")
        _only_fields(data, _DOCUMENTARY_SECTIONS | {"plies"}, "追加情報")
        for key in _DOCUMENTARY_SECTIONS.intersection(data):
            if data[key] is not None:
                _object(data[key], key)
        _check_annotation_content(data)
        plies = data.get("plies")
        if "plies" in data and (type(plies) is not int or plies < 0):
            raise ValueError("pliesは0以上の整数で指定してください。")
        if version not in (METADATA_VERSION, PLACEMENT_METADATA_VERSION):
            result_data = data.get("result") or {}
            state, outcome = result_data.get("state"), result_data.get("outcome")
            return ParsedMetadata(
                version=version, plies=plies,
                result=ResultAnnotations(
                    RecordState(state) if state is not None else None,
                    RecordOutcome(outcome) if outcome is not None else None,
                ),
                warnings=(Ki2Warning(Ki2ErrorKind.UNSUPPORTED_METADATA_VERSION,
                                     f"追加情報v{version}は未対応です。基本部分を表示します。", location),),
                resave_restrictions=(ResaveRestriction.UNKNOWN_METADATA_VERSION,),
            )
        extras = data.get("extras") or {}
        parsed = _known_metadata(data, plies, version, phase_search=extras.get("phase_search"))
        unknown_extras = extras.keys() - {"phase_search"}
        if version == PLACEMENT_METADATA_VERSION:
            if plies is None:
                raise ValueError("追加情報v2にはpliesが必要です。")
            parsed = replace(parsed, placement=_decode_placement(extras.get("placement_record"), complete=True))
            unknown_extras.discard("placement_record")
    except _DepthLimit as exc:
        raise Ki2ReadError(Ki2ErrorKind.METADATA_DEPTH, str(exc), source_name=source_name, location=location) from exc
    except _UnsupportedField as exc:
        raise Ki2ReadError(Ki2ErrorKind.UNSUPPORTED_METADATA_FIELD, str(exc), source_name=source_name, location=location) from exc
    except ValueError as exc:
        raise Ki2ReadError(Ki2ErrorKind.METADATA, str(exc), source_name=source_name, location=location) from exc

    if unknown_extras:
        return replace(
            parsed,
            warnings=(Ki2Warning(Ki2ErrorKind.UNSUPPORTED_METADATA_FIELD,
                                 "未知の追加注釈を原文で保持しています。", location),),
            resave_restrictions=(ResaveRestriction.UNKNOWN_METADATA_EXTRAS,),
        )
    return parsed
