"""Versioned, independent UTF-8 archives for a record analysis."""

from dataclasses import asdict, dataclass, field, fields
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from threading import Event

from source.engine.analysis_files import AnalysisFiles, EvaluationFiles, analysis_digest
from source.engine.search_info import CentipawnScore, MateScore, SearchEngine
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.usi_parser import (
    EXPERIMENTAL_MODEL_ID, EXPERIMENTAL_NODES, EXPERIMENTAL_PLACEMENT_MOVES, BestMoveKind,
    ExperimentalWDLSource, MAX_PV_MOVES, MAX_SEARCH_CANDIDATES, MAX_SEARCH_INFO_BYTES, ScoreBound,
    SearchProgress, USIIdentity, USIParser, WDL_MODEL_ID_PATTERN, WinDrawLoss,
)
from source.kifu.file_identity import OverwriteTarget, inspect_target
from source.kifu.model import GameRecord
from source.kifu.record_analysis import (
    PositionAnalysis, PositionAnalysisStatus, PositionCandidate, PositionWinRate, RecordAnalysis, RecordAnalysisRange,
    RecordAnalysisScope, RecordEngineProfile,
)
from source.kifu.replay import PreparedReplay, ReplayCancelled, ReplaySession


FORMAT = "roku-record-analysis"
VERSION = 2
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_INTEGER = (1 << 63) - 1
_CHUNK_BYTES = 256 * 1024
_HASH = re.compile(r"[0-9a-f]{64}")
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_WDL_MODEL_ID = re.compile(WDL_MODEL_ID_PATTERN)
_PROGRESS_FIELDS = tuple(field.name for field in fields(SearchProgress))


class RecordAnalysisFileError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class RecordAnalysisArchive:
    analysis: RecordAnalysis
    engine: RecordEngineProfile
    revision: int = field(init=False)
    positions: tuple[tuple[int, PositionAnalysis], ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "revision", self.analysis.revision)
        object.__setattr__(self, "positions", self.analysis.saved_results())


def _check_cancel(cancelled: Event | None) -> None:
    if cancelled is not None and cancelled.is_set():
        raise ReplayCancelled


def _payload_digest(payload: dict, cancelled: Event | None) -> str:
    # Match analysis_digest's sorted, compact ASCII JSON. Bound each call to
    # the C encoder so that the UI and cancellation can run between batches.
    rows = payload["positions"]
    if type(rows) is not list or len(rows) <= 64:
        return analysis_digest(payload)
    encoder = json.JSONEncoder(ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = sha256(b"{")
    for index, (key, value) in enumerate(sorted(payload.items())):
        if index:
            digest.update(b",")
        digest.update(encoder.encode(key).encode("ascii"))
        digest.update(b":")
        if key != "positions":
            digest.update(encoder.encode(value).encode("ascii"))
            continue
        digest.update(b"[")
        for start in range(0, len(rows), 64):
            _check_cancel(cancelled)
            if start:
                digest.update(b",")
            chunk = encoder.encode(rows[start:start + 64])
            digest.update(chunk[1:-1].encode("ascii"))
        digest.update(b"]")
    digest.update(b"}")
    return digest.hexdigest()


def _record_key(replay: PreparedReplay) -> dict:
    frame = replay.frames[0]
    record = replay.record
    placement = record.placement
    session = ReplaySession(replay)
    content = {
        "start": [session.phase, frame.side_to_move, frame.board, frame.black_hand, frame.white_hand,
                  session.promotion_ranks],
        "placement": None if placement is None else [placement.origin_id,
                                                     [[m.side, m.to_move().to_usi()] for m in placement.moves]],
        "moves": [move.to_usi() for move in record.moves] if isinstance(record, GameRecord) else [],
    }
    return {"sha256": analysis_digest(content), "last_ply": replay.total_plies, "placement_plies": replay.placement_plies}


def _score_data(score) -> dict | None:
    if isinstance(score, CentipawnScore):
        return {"kind": "cp", "value": score.value, "bound": score.bound.value}
    if isinstance(score, MateScore):
        return {"kind": "mate", "winner": score.winning_side, "plies": score.plies, "bound": score.bound.value}
    return None


def _progress_data(progress: SearchProgress | None) -> dict | None:
    if progress is None:
        return None
    return {key: value for key, value in asdict(progress).items() if value is not None}


def _candidate_data(candidate: PositionCandidate, sources: dict[str, SearchEngine],
                    profile: RecordEngineProfile) -> dict:
    data = {"rank": candidate.rank, "score": _score_data(candidate.score),
            "progress": _progress_data(candidate.progress), "pv": candidate.pv,
            "pv_truncated": candidate.pv_truncated}
    if (estimate := candidate.win_rate) is not None:
        engine, wdl = estimate.engine, estimate.wdl
        if (candidate.pv is None or candidate.pv.split(" ", 1)[0] != estimate.pv_first
                or candidate.progress.depth != estimate.depth):
            raise ValueError("候補とWDLの読み筋または探索深さが一致しません。")
        if (profile.wdl_enabled is not True or engine.identity != profile.identity
                or engine.run_id is None or _RUN_ID.fullmatch(engine.run_id) is None
                or sources.setdefault(engine.run_id, engine) != engine):
            raise ValueError("WDLの推定元または有効化状態が不正です。")
        data["wdl"] = {"version": wdl.version, "model_id": wdl.model_id, "phase": wdl.phase,
                       "win": wdl.win, "draw": wdl.draw, "loss": wdl.loss,
                       "source": engine.run_id, "kind": wdl.kind.value}
        if wdl.experimental is not None:
            data["wdl"]["experimental"] = asdict(wdl.experimental)
    return data


def _row_data(ply: int, result: PositionAnalysis, sources: dict[str, SearchEngine],
              profile: RecordEngineProfile) -> dict:
    best = result.reply
    data = {
        "ply": ply, "status": result.status.value, "score": _score_data(result.score), "depth": result.depth,
        "bestmove": None if best is None else best.move.to_usi() if best.move is not None else best.kind.value,
        "score_pv_first": result.score_pv_first, "reason": result.reason, "progress": _progress_data(result.progress),
        "candidates": [_candidate_data(row, sources, profile) for row in result.candidates],
    }
    if result.win_rate is not None:
        data["wdl_rank"] = 1
    return data


def _no_duplicates(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise RecordAnalysisFileError("JSONの項目名が重複しています。")
    return result


def _object(value, required, *, optional=()) -> dict:
    if type(value) is not dict or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ValueError("項目の構成が不正です。")
    return value


def _array(value, maximum: int) -> list:
    if type(value) is not list or len(value) > maximum:
        raise ValueError("配列の形式または件数が不正です。")
    return value


def _int(value, minimum: int = 0, maximum: int = _MAX_INTEGER) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("整数の型または範囲が不正です。")
    return value


def _nullable_int(value) -> int | None:
    return None if value is None else _int(value)


def _string(value, max_bytes: int = 4096, *, allow_empty: bool = False, multiline: bool = False) -> str:
    if (type(value) is not str or not allow_empty and not value or len(value.encode("utf-8")) > max_bytes
            or "\0" in value or (not multiline and ("\r" in value or "\n" in value))):
        raise ValueError("文字列の形式または長さが不正です。")
    return value


def _nullable_text(value, max_bytes: int = 4096, *, multiline: bool = False) -> str | None:
    return None if value is None else _string(value, max_bytes, multiline=multiline)


def _digest(value) -> str | None:
    if value is not None and (type(value) is not str or not _HASH.fullmatch(value)):
        raise ValueError("SHA-256の形式が不正です。")
    return value


def _decode_identity(value) -> USIIdentity:
    return USIIdentity(**{key: None if item is None else _string(item, 16 * 1024, allow_empty=True)
                          for key, item in _object(value, ("name", "author", "version")).items()})


def _decode_engine(value, *, version: int) -> RecordEngineProfile:
    fields = ("executable", "identity", "candidates", "files")
    profile = _object(value, fields if version == 1 else (*fields, "wdl_enabled"))
    name = _string(profile["executable"], allow_empty=True)
    identity = profile["identity"]
    count = profile["candidates"]
    if (identity is None) != (count is None):
        raise ValueError("エンジンの識別情報が不完全です。")
    if identity is not None:
        identity = _decode_identity(identity)
        count = _int(count, 1, MAX_SEARCH_CANDIDATES)
    wdl_enabled = profile.get("wdl_enabled")
    if wdl_enabled is not None and (type(wdl_enabled) is not bool or identity is None):
        raise ValueError("WDLの有効化状態が不正です。")
    files = profile["files"]
    if files is not None:
        files = _object(files, ("executable", "executable_sha256", "arguments_sha256", "options_sha256", "evaluation"))
        evaluation = files["evaluation"]
        if evaluation is not None:
            evaluation = _object(evaluation, ("kind", "name", "sha256"))
            kind, asset, digest = evaluation["kind"], _nullable_text(evaluation["name"]), _digest(evaluation["sha256"])
            if not ((kind == "file" and asset and digest) or (kind == "embedded" and asset is None and digest is None)):
                raise ValueError("評価ファイルの識別情報が不正です。")
            evaluation = EvaluationFiles(kind, asset, digest)
        arguments = _digest(files["arguments_sha256"])
        if arguments is None or identity is None or files["executable"] != name:
            raise ValueError("エンジンファイルの識別情報が不正です。")
        files = AnalysisFiles(name, _digest(files["executable_sha256"]), arguments, _digest(files["options_sha256"]), evaluation)
    return RecordEngineProfile(name, identity, count, files, wdl_enabled)


def _decode_wdl_sources(value, profile: RecordEngineProfile, maximum: int) -> dict[str, SearchEngine]:
    sources = {}
    for item in _array(value, maximum):
        source = _object(item, ("run_id", "generation", "identity", "executable"))
        run_id = _string(source["run_id"], 32)
        identity = _decode_identity(source["identity"])
        if (profile.wdl_enabled is not True or identity != profile.identity
                or _RUN_ID.fullmatch(run_id) is None or run_id in sources):
            raise ValueError("WDLの推定元が不正または重複しています。")
        sources[run_id] = SearchEngine(_int(source["generation"], 1), identity,
                                       _nullable_text(source["executable"]), run_id)
    return sources


def _decode_wdl(value, sources: dict[str, SearchEngine], phase: str, ply: int, rank: int, pv: str | None,
                stats: SearchProgress) -> PositionWinRate:
    data = _object(value, ("version", "model_id", "phase", "win", "draw", "loss", "source", "kind"),
                   optional=("experimental",))
    if data["version"] != "v1":
        raise ValueError("対応していないWDLの通信版です。")
    model_id = _string(data["model_id"], 64)
    win, draw, loss = (_int(data[key], 0, 1000) for key in ("win", "draw", "loss"))
    engine = sources.get(_string(data["source"], 32))
    first = pv.split(" ", 1)[0] if pv is not None else ""
    if (_WDL_MODEL_ID.fullmatch(model_id) is None or win + draw + loss != 1000 or data["phase"] != phase
            or engine is None or USIParser.parse_bestmove(first).kind is BestMoveKind.INVALID):
        raise ValueError("WDLの値、対象局面、候補または推定元が不正です。")
    trial = None
    if "experimental" in data:
        source = _object(data["experimental"], ("manifest_sha256", "accuracy"))
        manifest = _digest(source["manifest_sha256"])
        accuracy = _string(source["accuracy"], 4000, multiline=True)
        if (manifest is None or not accuracy.strip() or model_id != EXPERIMENTAL_MODEL_ID or phase != "placement" or rank != 1
                or ply + 1 not in EXPERIMENTAL_PLACEMENT_MOVES or (stats.nodes or 0) < EXPERIMENTAL_NODES):
            raise ValueError("試験的WDLの照合情報または適用局面が不正です。")
        trial = ExperimentalWDLSource(manifest, accuracy)
    wdl = WinDrawLoss("v1", model_id, phase, win, draw, loss, trial)
    if data["kind"] != wdl.kind.value:
        raise ValueError("WDLの区分が確認できません。")
    return PositionWinRate(engine, wdl, first, stats.depth)


def _decode_score(value):
    if value is None:
        return None
    if type(value) is dict and value.get("kind") == "cp":
        score = _object(value, ("kind", "value", "bound"))
        return CentipawnScore(_int(score["value"], -_MAX_INTEGER), ScoreBound(score["bound"]))
    score = _object(value, ("kind", "winner", "plies", "bound"))
    if score["kind"] != "mate" or score["winner"] not in (None, "black", "white"):
        raise ValueError("詰み評価の形式が不正です。")
    return MateScore(score["winner"], _nullable_int(score["plies"]), ScoreBound(score["bound"]))


def _decode_progress(value, cache: dict) -> SearchProgress | None:
    if value is None:
        return None
    statistics = _object(value, (), optional=_PROGRESS_FIELDS)
    # Validate before lookup: Python considers True and 1 equal.
    fields = {key: _string(item, MAX_SEARCH_INFO_BYTES) if key == "currmove" else _int(item)
              for key, item in statistics.items()}
    key = tuple(fields.items())
    if key in cache:
        return cache[key]
    result = SearchProgress(**fields)
    if len(cache) < 64:
        cache[key] = result
    return result


def _decode_row(value, limit: int, replay: PreparedReplay, sources: dict[str, SearchEngine] | None,
                progress_cache: dict) -> tuple[int, PositionAnalysis]:
    data = _object(value, ("ply", "status", "score", "depth", "bestmove", "score_pv_first", "reason", "progress",
                           "candidates"), optional=("wdl_rank",) if sources is not None else ())
    ply = _int(data["ply"], 0, replay.total_plies)
    status = PositionAnalysisStatus(data["status"])
    score = _decode_score(data["score"])
    depth = _nullable_int(data["depth"])
    best = data["bestmove"]
    reply = None
    if best is not None:
        best = _string(best, 6)
        reply = USIParser.parse_bestmove(best)
        if reply.kind is BestMoveKind.INVALID or (reply.move is not None and best != reply.move.to_usi()):
            raise ValueError("最終応答の形式が不正です。")
    first = _nullable_text(data["score_pv_first"], 6)
    if first is not None and USIParser.parse_bestmove(first).kind is BestMoveKind.INVALID:
        raise ValueError("評価値を報告した読み筋の初手が不正です。")
    reason = _nullable_text(data["reason"], 16 * 1024, multiline=True)
    progress = _decode_progress(data["progress"], progress_cache)
    candidates = []
    last_rank = 0
    for value in _array(data["candidates"], limit):
        row = _object(value, ("rank", "score", "progress", "pv", "pv_truncated"),
                      optional=("wdl",) if sources is not None else ())
        rank = _int(row["rank"], last_rank + 1, limit)
        stats = _decode_progress(row["progress"], progress_cache)
        pv, truncated = _nullable_text(row["pv"], MAX_SEARCH_INFO_BYTES), row["pv_truncated"]
        if (stats is None or type(truncated) is not bool or (truncated and pv is None) or
                (pv is not None and (len(pv.split()) > MAX_PV_MOVES or " ".join(pv.split()) != pv))):
            raise ValueError("候補手の読み筋または探索統計が不正です。")
        win_rate = None
        if "wdl" in row:
            phase = "placement" if ReplaySession(replay, ply).phase == "配置" else "match"
            win_rate = _decode_wdl(row["wdl"], sources, phase, ply, rank, pv, stats)
        candidates.append(PositionCandidate(rank, _decode_score(row["score"]), stats, pv, truncated, win_rate))
        last_rank = rank
    if status in (PositionAnalysisStatus.COMPLETE, PositionAnalysisStatus.NO_SCORE):
        if ((status is PositionAnalysisStatus.COMPLETE) != (score is not None) or reply is None
                or progress is None or reason is not None or (first is not None and score is None)):
            raise ValueError("完了した局面の評価または状態が不正です。")
    elif (status not in (PositionAnalysisStatus.UNAVAILABLE, PositionAnalysisStatus.FAILED) or not reason or candidates
          or any(item is not None for item in (score, depth, reply, progress, first))):
        raise ValueError("探索結果のない局面の状態が不正です。")
    result = PositionAnalysis(status, score, depth, reply, tuple(candidates), reason, progress, first)
    if ("wdl_rank" in data) != (result.win_rate is not None):
        raise ValueError("局面のWDL参照が順位1の候補と一致しません。")
    if "wdl_rank" in data:
        _int(data["wdl_rank"], 1, 1)
    return ply, result


def load_record_analysis(path: Path, replay: PreparedReplay, cancelled: Event | None = None) -> RecordAnalysisArchive:
    try:
        data = bytearray()
        if not S_ISREG(path.stat().st_mode):
            raise RecordAnalysisFileError("解析結果は通常ファイルから読み込んでください。")
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size > MAX_ARCHIVE_BYTES:
                raise RecordAnalysisFileError("解析結果ファイルが大きすぎます。")
            while True:
                _check_cancel(cancelled)
                chunk = stream.read(min(_CHUNK_BYTES, MAX_ARCHIVE_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_ARCHIVE_BYTES:
                    raise RecordAnalysisFileError("解析結果ファイルが大きすぎます。")
        _check_cancel(cancelled)
        root = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates)
        del data
        _check_cancel(cancelled)
        if type(root) is not dict or root.get("format") != FORMAT:
            raise RecordAnalysisFileError("棋譜解析のJSONファイルではありません。")
        version = root.get("version")
        if type(version) is not int or version not in (1, VERSION):
            raise RecordAnalysisFileError("対応していない解析結果ファイルのバージョンです。")
        _object(root, ("format", "version", "sha256", "analysis"))
        fields = ("record", "selection", "settings", "engine", "positions")
        payload = _object(root["analysis"], fields if version == 1 else (*fields, "wdl_sources"))
        source = _object(payload["record"], ("sha256", "last_ply", "placement_plies"))
        _digest(source["sha256"])
        _int(source["last_ply"])
        _nullable_int(source["placement_plies"])
        if source != _record_key(replay):
            raise RecordAnalysisFileError("開始局面・配置履歴・着手列が現在の棋譜と一致しません。")
        if _digest(root["sha256"]) != _payload_digest(payload, cancelled):
            raise RecordAnalysisFileError("解析結果ファイルの内容が破損しています。")
        selection = _object(payload["selection"], ("scope", "first", "last"))
        selection = RecordAnalysisRange(RecordAnalysisScope(selection["scope"]), selection["first"], selection["last"])
        search = _object(payload["settings"], ("mode", "value", "multipv", "response_limit_ms"))
        settings = AnalysisSearchSettings(AnalysisSearchMode(search["mode"]), _int(search["value"], 1),
                                          search["multipv"], search["response_limit_ms"])
        profile = _decode_engine(payload["engine"], version=version)
        analysis = RecordAnalysis(replay, selection, settings)
        sources = None if version == 1 else _decode_wdl_sources(payload["wdl_sources"], profile, len(analysis.plies))
        previous = -1
        progress_cache = {}
        for data in _array(payload["positions"], len(analysis.plies)):
            _check_cancel(cancelled)
            ply, result = _decode_row(data, profile.candidates or MAX_SEARCH_CANDIDATES, replay, sources, progress_cache)
            if ply <= previous or ply not in analysis.plies:
                raise ValueError("局面番号が重複しているか範囲外です。")
            analysis.store_result(ply, result)
            previous = ply
        _check_cancel(cancelled)
        return RecordAnalysisArchive(analysis, profile)
    except RecordAnalysisFileError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise RecordAnalysisFileError(f"解析結果を読み込めません。{exc}") from exc


def save_record_analysis(
    path: Path, archive: RecordAnalysisArchive, expected: OverwriteTarget | None, cancelled: Event | None = None,
) -> None:
    analysis = archive.analysis
    if path.suffix.casefold() != ".json":
        raise RecordAnalysisFileError("解析結果の保存先には拡張子が .json のファイルを選んでください。")
    temporary = None
    try:
        _check_cancel(cancelled)
        source = getattr(analysis.prepared.source, "file_source", None)
        _check_destination(path, expected, source)
        settings = analysis.settings
        payload = {"record": _record_key(analysis.prepared),
                   "selection": {"scope": analysis.selection.scope.value, "first": analysis.selection.first,
                                 "last": analysis.selection.last},
                   "settings": {**asdict(settings), "mode": settings.mode.value}, "engine": asdict(archive.engine),
                   "positions": [], "wdl_sources": []}
        sources: dict[str, SearchEngine] = {}
        for ply, result in archive.positions:
            _check_cancel(cancelled)
            payload["positions"].append(_row_data(ply, result, sources, archive.engine))
        for run_id, engine in sorted(sources.items()):
            _check_cancel(cancelled)
            payload["wdl_sources"].append({"run_id": run_id, "generation": engine.generation,
                                           "identity": asdict(engine.identity), "executable": engine.executable_name})
        root = {"format": FORMAT, "version": VERSION, "sha256": analysis_digest(payload), "analysis": payload}
        size = 0
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".roku-analysis-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            for chunk in encoder.iterencode(root):
                _check_cancel(cancelled)
                encoded = chunk.encode("utf-8")
                size += len(encoded)
                if size > MAX_ARCHIVE_BYTES:
                    raise RecordAnalysisFileError("解析結果ファイルのサイズ上限を超えました。")
                if stream.write(encoded) != len(encoded):
                    raise OSError("一時ファイルへの書き込みを完了できません。")
            stream.flush()
            os.fsync(stream.fileno())
        _check_destination(path, expected, source)
        _check_cancel(cancelled)
        if expected is not None:
            os.replace(temporary, path)
        elif os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    except RecordAnalysisFileError:
        raise
    except (OSError, ValueError) as exc:
        raise RecordAnalysisFileError(f"解析結果を保存できません。{exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _check_destination(path: Path, expected: OverwriteTarget | None, source) -> None:
    target = inspect_target(path)
    if target != expected:
        raise RecordAnalysisFileError("保存先が確認した時点から変更されました。")
    if source is not None and (path.resolve() in (source.path, source.resolved)
                               or target is not None and target.version.file_id == source.file_id):
        raise RecordAnalysisFileError("元の棋譜と同じファイルには保存できません。")
