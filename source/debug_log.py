"""Bounded diagnostic logs shared by the engine workers and the GUI."""

from __future__ import annotations

from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, replace
from enum import Enum
from functools import partial
from heapq import merge
from threading import Lock
from time import perf_counter_ns, time_ns


KiB = 1024
MiB = 1024 * KiB
PHASE_LABELS = {"配置": "配置フェーズ", "対局": "対局フェーズ"}


class LogSeat(Enum):
    BLACK = "black"
    WHITE = "white"
    SYSTEM = "system"


class LogDirection(Enum):
    INTERNAL = ""
    SEND = ">"
    RECEIVE = "<"
    STDERR = "!"


class LogKind(Enum):
    ENGINE = "engine"
    SYSTEM = "system"
    PHASE_END = "phase_end"
    MATCH_END = "match_end"
    PROTOCOL = "protocol"
    POSITION = "position"
    GO = "go"
    INFO = "info"
    BESTMOVE = "bestmove"
    TURN = "turn"
    SEARCH = "search"
    ACCEPTED = "accepted"
    WAITING = "waiting"
    COMMITTED = "committed"
    CANCELLED = "cancelled"
    PAUSE_REQUESTED = "pause_requested"
    PAUSE_COMPLETED = "pause_completed"
    RESUME_REQUESTED = "resume_requested"
    RESUME_COMPLETED = "resume_completed"
    SEARCH_CANCELLED_FOR_PAUSE = "search_cancelled_for_pause"
    SEARCH_RESTARTED = "search_restarted"
    AI_WAIT_PAUSED = "ai_wait_paused"
    AI_WAIT_RESUMED = "ai_wait_resumed"
    PAUSE_FAILED = "pause_failed"
    ENDED = "ended"
    ERROR = "error"
    OVERSIZED = "oversized"


PAUSE_EVENT_LABELS = {
    LogKind.PAUSE_REQUESTED: "一時停止要求",
    LogKind.PAUSE_COMPLETED: "停止完了",
    LogKind.RESUME_REQUESTED: "再開要求",
    LogKind.RESUME_COMPLETED: "再開完了",
    LogKind.SEARCH_CANCELLED_FOR_PAUSE: "一時停止による取消",
    LogKind.SEARCH_RESTARTED: "再開後の探索",
    LogKind.AI_WAIT_PAUSED: "着手反映待機を停止",
    LogKind.AI_WAIT_RESUMED: "着手反映待機を再開",
    LogKind.PAUSE_FAILED: "停止失敗",
}


class LogLoss(Enum):
    WAITING = "waiting"
    RETENTION = "retention"
    INDEX = "index"
    TRUNCATED = "truncated"
    OVERSIZED = "oversized"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class DebugLogLimits:
    waiting_rows: int = 2_048
    waiting_bytes: int = 2 * MiB
    drain_interval_ms: int = 33
    drain_rows: int = 64
    drain_bytes: int = 128 * KiB
    drain_budget_ms: int = 4
    retained_rows: int = 10_000
    retained_bytes: int = 8 * MiB
    line_bytes: int = 16 * KiB
    index_rows: int = 2_000
    index_bytes: int = MiB

    def __post_init__(self) -> None:
        if (min(self.waiting_rows, self.retained_rows, self.index_rows, self.drain_rows,
                self.drain_interval_ms, self.drain_budget_ms, self.waiting_bytes,
                self.retained_bytes, self.index_bytes, self.line_bytes) < 1
                or self.drain_bytes < self.line_bytes):
            raise ValueError("Invalid debug log limits")


def _bounded_utf8(text: str, limit: int) -> tuple[str, int, bool]:
    # Every code point needs at least one byte. Never encode an arbitrarily large input.
    data = text[:limit].encode("utf-8", errors="replace")
    if len(text) <= limit and len(data) <= limit:
        return text, len(data), False
    suffix = "…".encode() if limit >= 3 else b"." * limit
    clipped = data[:limit - len(suffix)].decode("utf-8", errors="ignore") + suffix.decode()
    return clipped, len(clipped.encode("utf-8")), True


@dataclass(frozen=True, slots=True)
class LogEngine:
    generation: int
    executable: str
    name: str = ""
    author: str = ""
    version: str = ""

    def __post_init__(self) -> None:
        for name in ("executable", "name", "author", "version"):
            object.__setattr__(self, name, _bounded_utf8(getattr(self, name), 256)[0])


@dataclass(frozen=True, slots=True)
class LogContext:
    seat: LogSeat = LogSeat.SYSTEM
    series_id: int | None = None
    match_id: int | None = None
    search_id: int | None = None
    engine: LogEngine | None = None
    turn_id: int | None = None
    revision: int | None = None
    undo_generation: int | None = None
    phase: str | None = None
    confirmed_plies: int | None = None
    target_ply: int | None = None
    phase_ply: int | None = None
    seat_ply: int | None = None
    ai_seats: tuple[LogSeat, ...] | None = None
    max_search_phase_ply: int | None = None  # Only set for a closed phase.

    @property
    def search_key(self) -> tuple[int | None, int | None, LogSeat, int | None, int] | None:
        if self.search_id is None:
            return None
        return (self.series_id, self.match_id, self.seat,
                self.engine.generation if self.engine is not None else None, self.search_id)

    @property
    def turn_key(self) -> TurnKey:
        return TurnKey(self.series_id, self.match_id, self.undo_generation,
                       self.phase, self.seat, self.seat_ply)


@dataclass(frozen=True, slots=True)
class TurnKey:
    series_id: int | None
    match_id: int | None
    undo_generation: int | None
    phase: str | None
    seat: LogSeat
    seat_ply: int | None


@dataclass(frozen=True, slots=True)
class LogEntry:
    sequence: int
    utc_ns: int
    monotonic_ns: int
    kind: LogKind
    direction: LogDirection
    context: LogContext
    text: str
    text_bytes: int
    truncated: bool = False


_BULK = {LogKind.INFO, LogKind.ENGINE}
_SEATS = tuple(LogSeat)


def _shares(total: int) -> tuple[int, ...]:
    # Four shares per AI, two for system logs. Keep both AI lanes usable with small limits.
    system = max(1, total // 5) if total >= 3 else 0
    black = (total - system + 1) // 2
    return black, total - system - black, system


class _Lane:
    def __init__(self, rows: int, size: int):
        self.rows, self.size = rows, size
        self.entries: deque[LogEntry] = deque()
        self.bytes = 0


class _Buffer:
    """Ordered FIFO lanes. Log text is held exactly once in each buffer."""

    def __init__(self, rows: int, size: int):
        self.lanes = {(seat, important): _Lane(0, 0) for seat in _SEATS for important in (False, True)}
        self.rows = self.bytes = 0
        self.resize(rows, size, None)

    def resize(self, rows: int, size: int, evicted) -> None:
        for seat, row_share, byte_share in zip(_SEATS, _shares(rows), _shares(size)):
            bulk, important = self.lanes[seat, False], self.lanes[seat, True]
            important.rows, important.size = row_share, byte_share
            bulk.rows = max(0, row_share - max(1, row_share // 8))
            bulk.size = max(0, byte_share - max(1, byte_share // 8))
            while len(bulk.entries) > bulk.rows or bulk.bytes > bulk.size:
                evicted(self._pop(bulk))
            while (len(important.entries) + len(bulk.entries) > important.rows
                   or important.bytes + bulk.bytes > important.size):
                evicted(self._pop(bulk if bulk.entries else important))

    def _pop(self, lane: _Lane) -> LogEntry:
        entry = lane.entries.popleft()
        lane.bytes -= entry.text_bytes
        self.bytes -= entry.text_bytes
        self.rows -= 1
        return entry

    def add(self, entry: LogEntry, evicted) -> bool:
        important = self.lanes[entry.context.seat, True]
        bulk = self.lanes[entry.context.seat, False]
        if entry.kind in _BULK:
            rows = min(bulk.rows, important.rows - len(important.entries))
            size = min(bulk.size, important.size - important.bytes)
            if rows < 1 or entry.text_bytes > size:
                return False
            while len(bulk.entries) >= rows or bulk.bytes + entry.text_bytes > size:
                evicted(self._pop(bulk))
            lane = bulk
        else:
            if not important.rows or entry.text_bytes > important.size:
                return False
            while (len(important.entries) + len(bulk.entries) >= important.rows
                   or important.bytes + bulk.bytes + entry.text_bytes > important.size):
                evicted(self._pop(bulk if bulk.entries else important))
            lane = important
        lane.entries.append(entry)
        lane.bytes += entry.text_bytes
        self.bytes += entry.text_bytes
        self.rows += 1
        return True

    def take(self, remaining: int) -> LogEntry | None:
        heads = (lane for lane in self.lanes.values() if lane.entries)
        lane = min(heads, key=lambda item: item.entries[0].sequence, default=None)
        if lane is None or lane.entries[0].text_bytes > remaining:
            return None
        return self._pop(lane)

    def entries(self, *, newest_first: bool = False):
        streams = (reversed(lane.entries) if newest_first else lane.entries for lane in self.lanes.values())
        return merge(*streams, key=lambda item: item.sequence, reverse=newest_first)

    def freeze_lanes(self) -> tuple[tuple[LogEntry, ...], ...]:
        return tuple(tuple(lane.entries) for lane in self.lanes.values() if lane.entries)


class DebugLogInbox:
    """Thread-safe ingress. Workers never post one Qt event per log entry."""

    def __init__(self, limits: DebugLogLimits = DebugLogLimits()):
        self.limits = limits
        self._lock = Lock()
        self._capture = (True, 0)
        self._closed = False
        self._sequence = 0
        self._buffer = _Buffer(limits.waiting_rows, limits.waiting_bytes)
        self._losses: Counter[tuple[LogLoss, LogSeat, LogKind]] = Counter()

    @property
    def enabled(self) -> bool:
        return self._capture[0]

    @property
    def capture_token(self) -> tuple[bool, int]:
        return self._capture

    def _lose(self, cause: LogLoss, entry: LogEntry) -> None:
        self._losses[cause, entry.context.seat, entry.kind] += 1

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if self._closed or self.enabled == enabled:
                return
            self._capture = enabled, self._capture[1] + 1
            if not enabled:
                for entry in self._buffer.entries():
                    self._lose(LogLoss.DISABLED, entry)
                self._buffer = _Buffer(self.limits.waiting_rows, self.limits.waiting_bytes)

    def clear(self) -> None:
        with self._lock:
            self._capture = self.enabled, self._capture[1] + 1
            self._buffer = _Buffer(self.limits.waiting_rows, self.limits.waiting_bytes)
            self._losses.clear()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._capture = False, self._capture[1] + 1
            self._buffer = _Buffer(self.limits.waiting_rows, self.limits.waiting_bytes)

    def post(self, kind: LogKind, text: str, context: LogContext, direction=LogDirection.INTERNAL,
             *, observed_ns: int | None = None, utc_ns: int | None = None,
             capture: tuple[bool, int] | None = None) -> None:
        if capture is None:
            capture = self._capture
        if not capture[0] or self._capture is not capture:
            return
        text, size, truncated = _bounded_utf8(text, self.limits.line_bytes)
        text = text.replace("\r", "␍").replace("\n", "␊").replace("\u2028", "␊").replace("\u2029", "␊")
        if len(text) and any(marker in text for marker in ("␍", "␊")):
            text, size, shortened = _bounded_utf8(text, self.limits.line_bytes)
            truncated |= shortened
        utc = time_ns() if utc_ns is None else utc_ns
        stamp = perf_counter_ns() if observed_ns is None else observed_ns
        with self._lock:
            if self._capture is not capture:
                return
            self._sequence += 1
            entry = LogEntry(self._sequence, utc, stamp, kind, direction, context, text, size, truncated)
            if truncated:
                self._lose(LogLoss.TRUNCATED, entry)
            if kind is LogKind.OVERSIZED:
                self._lose(LogLoss.OVERSIZED, entry)
            if not self._buffer.add(entry, partial(self._lose, LogLoss.WAITING)):
                self._lose(LogLoss.WAITING, entry)

    def take(self, remaining: int) -> LogEntry | None:
        with self._lock:
            return self._buffer.take(remaining)

    def stats(self) -> tuple[int, int, Counter]:
        with self._lock:
            return self._buffer.rows, self._buffer.bytes, self._losses.copy()


@dataclass(slots=True)
class SearchLog:
    context: LogContext
    first_indexed_sequence: int
    rows: int = 0
    start_observed: bool = False
    partial: bool = False
    latest_boundary: LogKind | None = None
    boundary_ns: int = -1
    cancelled_for_pause: bool = False
    restarted: bool = False

    def observe(self, entry: LogEntry, retained: bool) -> None:
        self.rows += int(retained)
        self.partial |= not retained or entry.truncated
        self.start_observed |= retained and entry.kind is LogKind.SEARCH
        self.cancelled_for_pause |= entry.kind is LogKind.SEARCH_CANCELLED_FOR_PAUSE
        self.restarted |= entry.kind is LogKind.SEARCH_RESTARTED
        if entry.kind in _BOUNDARIES and entry.monotonic_ns >= self.boundary_ns:
            self.latest_boundary = entry.kind
            self.boundary_ns = entry.monotonic_ns


class TurnLogState(Enum):
    AVAILABLE = "available"
    EVICTED = "evicted"
    HUMAN = "human"
    NOT_STARTED = "not_started"
    UNKNOWN = "unknown"


_IN_PROGRESS = {LogKind.TURN, LogKind.SEARCH, LogKind.BESTMOVE, LogKind.ACCEPTED, LogKind.WAITING,
                LogKind.AI_WAIT_PAUSED, LogKind.AI_WAIT_RESUMED, LogKind.SEARCH_RESTARTED}
_BOUNDARIES = _IN_PROGRESS | {LogKind.COMMITTED, LogKind.CANCELLED, LogKind.ENDED, LogKind.ERROR,
                             LogKind.PAUSE_FAILED, LogKind.SEARCH_CANCELLED_FOR_PAUSE}


class DebugLogBook:
    """GUI-thread journal and a bounded index, including recent eviction markers."""

    def __init__(self, limits: DebugLogLimits = DebugLogLimits()):
        self.limits = limits
        self._buffer = _Buffer(limits.retained_rows, limits.retained_bytes)
        self._retained_sequences: set[int] = set()
        self.retention_revision = 0
        self._index: OrderedDict[tuple, tuple[SearchLog, int]] = OrderedDict()
        self.index_bytes = 0
        self.losses: Counter[tuple[LogLoss, LogSeat, LogKind]] = Counter()

    @property
    def size(self) -> tuple[int, int]:
        return self._buffer.rows, self._buffer.bytes

    def _evict(self, entry: LogEntry) -> None:
        self._retained_sequences.remove(entry.sequence)
        self.retention_revision += 1
        self.losses[LogLoss.RETENTION, entry.context.seat, entry.kind] += 1
        if indexed := self._index.get(entry.context.search_key):
            group, _ = indexed
            if entry.sequence >= group.first_indexed_sequence:
                group.rows -= 1
            group.partial = True
            if entry.kind == LogKind.SEARCH:
                group.start_observed = False

    def append(self, entry: LogEntry) -> bool:
        retained = self._buffer.add(entry, self._evict)
        if retained:
            self._retained_sequences.add(entry.sequence)
        else:
            self.losses[LogLoss.RETENTION, entry.context.seat, entry.kind] += 1
        key = entry.context.search_key
        if key is None:
            return retained
        indexed = self._index.get(key)
        if indexed is None:
            engine = entry.context.engine
            identity_bytes = (sum(len(value.encode("utf-8", errors="replace")) for value in
                                  (engine.executable, engine.name, engine.author, engine.version))
                              if engine is not None else 0)
            cost = 256 + identity_bytes
            if cost > self.limits.index_bytes:
                self.losses[LogLoss.INDEX, entry.context.seat, entry.kind] += 1
                return retained
            group = SearchLog(entry.context, entry.sequence)
            self._index[key] = group, cost
            self.index_bytes += cost
        else:
            group, _ = indexed
            self._index.move_to_end(key)
        group.observe(entry, retained)
        while len(self._index) > self.limits.index_rows or self.index_bytes > self.limits.index_bytes:
            _, (oldest, cost) = self._index.popitem(last=False)
            self.index_bytes -= cost
            self.losses[LogLoss.INDEX, oldest.context.seat, LogKind.SEARCH] += 1
        return retained

    def entries(self, *, newest_first: bool = False):
        return self._buffer.entries(newest_first=newest_first)

    def freeze_lanes(self) -> tuple[tuple[LogEntry, ...], ...]:
        return self._buffer.freeze_lanes()

    def set_retained_rows(self, rows: int) -> None:
        if rows != self.limits.retained_rows:
            self.limits = replace(self.limits, retained_rows=rows)
            self._buffer.resize(rows, self.limits.retained_bytes, self._evict)

    def is_retained(self, sequence: int) -> bool:
        return sequence in self._retained_sequences

    def searches(self) -> tuple[SearchLog, ...]:
        return tuple(replace(group) for group, _ in self._index.values())

    def search_contexts(self):
        return (group.context for group, _ in self._index.values())

    def turn_logs(self, key: TurnKey) -> tuple[TurnLogState, tuple[SearchLog, ...]]:
        groups = {group.context.search_key: replace(group) for group, _ in self._index.values()
                  if group.context.turn_key == key}
        roles = None
        closed_at = None
        recovered = {}
        frontier = None
        ended = False
        for entry in self._buffer.entries(newest_first=True):
            context = entry.context
            if context.search_id is not None and context.turn_key == key:
                indexed = groups.get(context.search_key)
                if indexed is None or entry.sequence < indexed.first_indexed_sequence:
                    # Recover all matching retained searches, including expired index entries.
                    if context.search_key not in recovered:
                        recovered[context.search_key] = (replace(indexed) if indexed is not None else
                                                         SearchLog(context, entry.sequence, partial=True))
                    group = recovered[context.search_key]
                    group.first_indexed_sequence = entry.sequence
                    group.observe(entry, True)
            if context.series_id == key.series_id and context.match_id == key.match_id:
                if entry.kind is LogKind.MATCH_END and context.undo_generation == key.undo_generation:
                    ended = True
                if roles is None:
                    roles = context.ai_seats
                if (frontier is None and context.search_id is not None
                        and entry.kind in _BOUNDARIES):
                    frontier = entry
                if (closed_at is None and context.phase == key.phase
                        and context.undo_generation == key.undo_generation):
                    closed_at = context.max_search_phase_ply
        groups = tuple(sorted((groups | recovered).values(),
                              key=lambda group: group.first_indexed_sequence))
        if any(group.rows for group in groups):
            return TurnLogState.AVAILABLE, groups
        if groups:
            return TurnLogState.EVICTED, groups
        if roles is not None and key.seat not in roles:
            return TurnLogState.HUMAN, ()
        # Even without knowing which seat played first, neither seat could start this round.
        if closed_at is not None and key.seat_ply is not None and 2 * key.seat_ply - 1 > closed_at:
            return TurnLogState.NOT_STARTED, ()
        if frontier is not None and not ended and closed_at is None and key.seat_ply is not None:
            context = frontier.context
            if (frontier.kind in _IN_PROGRESS and context.phase == key.phase
                    and context.undo_generation == key.undo_generation and context.seat != key.seat
                    and context.phase_ply == 2 * key.seat_ply - 1):
                return TurnLogState.NOT_STARTED, ()
        return TurnLogState.UNKNOWN, ()

    def clear(self) -> None:
        self._buffer = _Buffer(self.limits.retained_rows, self.limits.retained_bytes)
        self._retained_sequences.clear()
        self.retention_revision += 1
        self._index.clear()
        self.index_bytes = 0
        self.losses.clear()

    def drain(self, inbox: DebugLogInbox) -> tuple[LogEntry, ...]:
        deadline = perf_counter_ns() + self.limits.drain_budget_ms * 1_000_000
        remaining = self.limits.drain_bytes
        batch = []
        for _ in range(self.limits.drain_rows):
            if batch and perf_counter_ns() >= deadline:
                break
            entry = inbox.take(remaining)
            if entry is None:
                break
            remaining -= entry.text_bytes
            self.append(entry)
            batch.append(entry)
        return tuple(batch)
