"""Versioned, bounded streaming export of an immutable debug-log capture."""

from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from enum import Enum
from heapq import merge
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time_ns

from source.debug_log import (
    PAUSE_EVENT_LABELS, PHASE_LABELS, DebugLogBook, DebugLogInbox, LogContext, LogEngine, LogEntry, LogKind, LogSeat, MiB,
)
from source.kifu.file_identity import OverwriteTarget, inspect_target


FORMAT_ID = "rokuroku-debug-log"
FORMAT_VERSION = 1
MAX_SNAPSHOT_ROWS = 50_000
MAX_SNAPSHOT_TEXT_BYTES = 8 * MiB
WRITE_BUFFER_BYTES = 64 * 1024
MAX_RECORD_BYTES = 128 * 1024

_SEATS = {LogSeat.BLACK: "先手", LogSeat.WHITE: "後手", LogSeat.SYSTEM: "システム"}
_EVENTS = {
    LogKind.TURN: "AI手番開始", LogKind.SEARCH: "探索開始", LogKind.ACCEPTED: "合法受理",
    LogKind.WAITING: "着手反映待機", LogKind.COMMITTED: "着手確定", LogKind.CANCELLED: "取消",
    LogKind.ERROR: "異常", LogKind.OVERSIZED: "受信行の上限超過", LogKind.ENDED: "終了",
    **PAUSE_EVENT_LABELS,
}
LOSS_LABELS = {
    "waiting": "取り込み待ち超過", "retention": "保持上限による削除", "index": "探索索引の削除・未登録",
    "truncated": "本文の省略", "oversized": "USI受信上限超過", "disabled": "記録停止時の未取り込み",
}
_CONTEXT_FIELDS = tuple(field.name for field in fields(LogContext) if field.name not in ("seat", "engine", "ai_seats"))


class ExportFormat(Enum):
    TEXT = "txt"
    JSON_LINES = "jsonl"


class ExportScope(Enum):
    ALL = "all"
    MATCH = "match"
    SEAT = "seat"
    SEARCH = "search"


@dataclass(frozen=True, slots=True)
class ExportSelection:
    scope: ExportScope
    match: tuple[int | None, int] | None = None
    seat: LogSeat | None = None
    search: tuple[int | None, int | None, LogSeat, int | None, int] | None = None

    def __post_init__(self) -> None:
        if (not isinstance(self.scope, ExportScope)
                or (self.scope is ExportScope.MATCH) != (self.match is not None)
                or (self.scope is ExportScope.SEAT) != (self.seat is not None)
                or (self.scope is ExportScope.SEARCH) != (self.search is not None)):
            raise ValueError("ログの保存対象を指定してください。")

    def matches(self, context: LogContext) -> bool:
        if self.scope is ExportScope.MATCH:
            return (context.series_id, context.match_id) == self.match
        if self.scope is ExportScope.SEAT:
            return context.seat is self.seat
        if self.scope is ExportScope.SEARCH:
            return context.search_key == self.search
        return True

    def label(self) -> str:
        if self.match is not None:
            return f"シリーズ {self.match[0]} ／ 対局 {self.match[1]}"
        if self.seat is not None:
            return f"{_SEATS[self.seat]}（全保持範囲）"
        if self.search is not None:
            series, match, seat, generation, search = self.search
            return f"シリーズ {series} ／ 対局 {match} ／ {_SEATS[seat]} ／ 起動世代 {generation} ／ 探索 {search}"
        return "保持中の全ログ"

    def metadata(self) -> dict:
        data = {"scope": self.scope.value}
        if self.match is not None:
            data.update(series_id=self.match[0], match_id=self.match[1])
        if self.seat is not None:
            data["seat"] = self.seat.value
        if self.search is not None:
            series, match, seat, generation, search = self.search
            data.update(series_id=series, match_id=match, seat=seat.value, engine_generation=generation, search_id=search)
        return data


@dataclass(frozen=True, slots=True)
class ExportRange:
    rows: int
    text_bytes: int
    first_sequence: int | None
    last_sequence: int | None


@dataclass(frozen=True, slots=True)
class ExportSnapshot:
    lanes: tuple[tuple[LogEntry, ...], ...]
    selection: ExportSelection
    captured_utc_ns: int
    retained: ExportRange
    retained_limit: int
    text_limit: int
    waiting_rows: int
    losses: tuple[tuple[str, str, str, int], ...]

    def entries(self):
        return (entry for entry in merge(*self.lanes, key=lambda item: item.sequence)
                if self.selection.matches(entry.context))


def capture_export(book: DebugLogBook, inbox: DebugLogInbox, selection: ExportSelection) -> ExportSnapshot:
    """Freeze GUI-thread journal references. Filtering, merging and encoding happen off-thread."""
    rows, size = book.size
    if rows > MAX_SNAPSHOT_ROWS or size > MAX_SNAPSHOT_TEXT_BYTES:
        raise LogExportError("保持容量がログ保存の上限を超えています。")
    lanes = book.freeze_lanes()
    first = min((lane[0].sequence for lane in lanes), default=None)
    last = max((lane[-1].sequence for lane in lanes), default=None)
    pending, _, ingress_losses = inbox.stats()
    losses = tuple(sorted((cause.value, seat.value, kind.value, count)
                          for (cause, seat, kind), count in (ingress_losses + book.losses).items()))
    return ExportSnapshot(lanes, selection, time_ns(), ExportRange(rows, size, first, last),
                          book.limits.retained_rows, book.limits.retained_bytes, pending, losses)


class LogExportError(Exception):
    pass


class LogExportCancelled(Exception):
    pass


@dataclass(frozen=True, slots=True)
class ExportResult:
    destination: Path
    rows: int
    bytes_written: int
    warning: str | None = None


def export_destination(path: Path, output_format: ExportFormat) -> Path:
    suffix = "." + output_format.value
    if path.suffix.lower() != suffix:
        path = path.with_name(path.name + suffix)
    return path


def _check_cancel(cancelled) -> None:
    if cancelled():
        raise LogExportCancelled()


def inspect_destination(path: Path, cancelled) -> OverwriteTarget | None:
    _check_cancel(cancelled)
    if not path.is_absolute() or not path.name:
        raise LogExportError("保存先に絶対パスのファイル名を指定してください。")
    try:
        target = inspect_target(path)
    except (OSError, RuntimeError) as exc:
        raise LogExportError(f"保存先を確認できません。{exc}") from exc
    _check_cancel(cancelled)
    return target


def _selected_range(snapshot: ExportSnapshot, cancelled) -> ExportRange:
    rows = size = 0
    first = last = None
    for entry in snapshot.entries():
        if rows % 512 == 0:
            _check_cancel(cancelled)
        if first is None:
            first = entry.sequence
        last = entry.sequence
        rows += 1
        size += entry.text_bytes
    return ExportRange(rows, size, first, last)


def _utc(ns: int) -> str:
    seconds, fraction = divmod(ns, 1_000_000_000)
    date = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{date}.{fraction:09d}Z"


def _metadata(snapshot: ExportSnapshot, selected: ExportRange, exported_ns: int) -> dict:
    return {
        "type": "metadata", "format": FORMAT_ID, "version": FORMAT_VERSION,
        "captured_at_utc": _utc(snapshot.captured_utc_ns), "exported_at_utc": _utc(exported_ns),
        "selection": snapshot.selection.metadata(), "ordering": "sequence",
        "retained_range": asdict(snapshot.retained), "exported_range": asdict(selected),
        "limits": {"retained_rows": snapshot.retained_limit, "retained_text_bytes": snapshot.text_limit},
        "waiting_rows_excluded": snapshot.waiting_rows,
        "losses": {"scope": "shared_log_since_clear", "selected_range_counts": None,
                   "counts": [{"cause": cause, "seat": seat, "kind": kind, "count": count}
                              for cause, seat, kind, count in snapshot.losses]},
    }


def _entry_metadata(entry: LogEntry) -> dict:
    context = entry.context
    identity = {name: getattr(context, name) for name in _CONTEXT_FIELDS}
    identity.update(seat=context.seat.value, engine=asdict(context.engine) if context.engine is not None else None,
                    ai_seats=[seat.value for seat in context.ai_seats] if context.ai_seats is not None else None)
    return {"type": "log", "sequence": entry.sequence, "utc_ns": entry.utc_ns, "monotonic_ns": entry.monotonic_ns,
            "kind": entry.kind.value, "direction": entry.direction.value, "context": identity,
            "text": entry.text, "truncated": entry.truncated}


def _json_lines(snapshot: ExportSnapshot, selected: ExportRange, exported_ns: int):
    yield json.dumps(_metadata(snapshot, selected, exported_ns), ensure_ascii=False, separators=(",", ":"))
    for entry in snapshot.entries():
        yield json.dumps(_entry_metadata(entry), ensure_ascii=False, separators=(",", ":"))


def _engine_name(engine: LogEngine | None) -> str:
    if engine is None:
        return ""
    return " ".join((engine.name or engine.executable).split())


def _text_lines(snapshot: ExportSnapshot, selected: ExportRange, exported_ns: int):
    yield f"RokuRokuGUI デバッグログ ({FORMAT_ID} v{FORMAT_VERSION})"
    yield f"保存日時 UTC {_utc(exported_ns)} ／ 取得日時 UTC {_utc(snapshot.captured_utc_ns)}"
    yield f"保存対象 {snapshot.selection.label()} ／ 順序 ログ連番"
    retained = snapshot.retained
    yield (f"共有履歴 {retained.rows:,}行・{retained.text_bytes:,}バイト・連番 {retained.first_sequence}–{retained.last_sequence}"
           f" ／ 上限 {snapshot.retained_limit:,}行・{snapshot.text_limit:,}バイト")
    yield f"出力範囲 {selected.rows:,}行・{selected.text_bytes:,}バイト・連番 {selected.first_sequence}–{selected.last_sequence}"
    yield f"取得時の未取り込み {snapshot.waiting_rows:,}行は出力範囲外"
    yield "欠落情報（最後の消去以降の共有履歴全体。保存対象範囲だけの内訳は不明）"
    if not snapshot.losses:
        yield "  記録された欠落なし"
    for cause, seat, kind, count in snapshot.losses:
        yield f"  {LOSS_LABELS[cause]} ／ {_SEATS[LogSeat(seat)]} ／ {kind} ／ {count:,}件"
    previous_scope = previous_search = None
    for entry in snapshot.entries():
        context = entry.context
        phase = PHASE_LABELS.get(context.phase, "フェーズ指定なし")
        scope = context.series_id, context.match_id, phase
        if previous_scope != scope:
            yield ""
            yield f"━━ シリーズ {scope[0] if scope[0] is not None else '未所属'} ／ 対局 {scope[1] if scope[1] is not None else '未所属'} ／ {phase} ━━"
            previous_scope, previous_search = scope, None
        seat = _SEATS[context.seat]
        engine = _engine_name(context.engine)
        if context.search_key is not None and context.search_key != previous_search:
            turn = f" 第{context.seat_ply}手" if context.seat_ply is not None else ""
            ply = f" ／ {phase}{context.phase_ply}手目・通算{context.target_ply}手目" if context.phase_ply is not None else ""
            generation = f"・待った世代 {context.undo_generation}" if context.undo_generation is not None else ""
            yield f"── {seat}{turn}{ply} ／ {engine or 'エンジン名未取得'} ／ 探索 {context.search_id}{generation} ──"
        previous_search = context.search_key
        direction = f" {entry.direction.value}" if entry.direction.value else ""
        name = f" / {engine}" if engine else ""
        event = _EVENTS.get(entry.kind)
        text = f"{event} {entry.text}" if event and event != entry.text else entry.text
        cut = " [本文省略]" if entry.truncated else ""
        yield f"{_utc(entry.utc_ns)} #{entry.sequence} [{seat}{name}]{direction} {text}{cut}"


def save_debug_log(snapshot: ExportSnapshot, destination: Path, output_format: ExportFormat,
                   approved: OverwriteTarget | None, cancelled) -> ExportResult:
    _check_cancel(cancelled)
    selected = _selected_range(snapshot, cancelled)
    _check_cancel(cancelled)
    if not selected.rows:
        raise LogExportError("保存対象に該当する保持ログがありません。")
    if inspect_destination(destination, cancelled) != approved:
        raise LogExportError("保存先が変更されました。保存先を選び直してください。")

    exported_ns = time_ns()
    lines = (_json_lines if output_format is ExportFormat.JSON_LINES else _text_lines)(snapshot, selected, exported_ns)
    temp = None
    bytes_written = 0
    failure = None
    warning = None
    step = "一時ファイルを作成できません"
    try:
        with NamedTemporaryFile(mode="wb", dir=destination.parent, prefix=".roku-debug-", suffix=".tmp",
                                delete=False, buffering=WRITE_BUFFER_BYTES) as stream:
            temp = Path(stream.name)
            step = "一時ファイルへの書き込みを完了できません"
            for line in lines:
                _check_cancel(cancelled)
                data = (line + "\n").encode("utf-8", errors="backslashreplace")
                if len(data) > MAX_RECORD_BYTES:
                    raise LogExportError("出力レコードが容量上限を超えています。")
                if stream.write(data) != len(data):
                    raise OSError("書き込まれたバイト数が不足しています。")
                bytes_written += len(data)
            stream.flush()
            os.fsync(stream.fileno())
        if approved is not None and inspect_destination(destination, cancelled) != approved:
            raise LogExportError("上書き対象が変更・交換・削除されました。保存先を選び直してください。")
        _check_cancel(cancelled)
        step = "保存先へログを公開できません"
        if approved is not None:
            os.replace(temp, destination)
        elif os.name == "nt":
            os.rename(temp, destination)
        else:
            os.link(temp, destination)
    except OSError as exc:
        failure = LogExportError(f"{step}。{exc}")
        raise failure from exc
    except Exception as exc:
        failure = exc
        raise
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError as exc:
                warning = f"一時ファイルを回収できませんでした。{exc}"
                if failure is not None:
                    failure.add_note(warning)
    return ExportResult(destination, selected.rows, bytes_written, warning)
