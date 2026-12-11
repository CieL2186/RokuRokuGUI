from __future__ import annotations

from dataclasses import dataclass, field

from source.core.position import PositionKey


@dataclass(frozen=True, slots=True)
class RepetitionEntry:
    ply: int
    key: PositionKey
    mover: str | None = None
    gave_check: bool = False
    mutual_entry_plies: int | None = field(default=None, compare=False)


class RepetitionHistory:
    """Track committed battle positions and their occurrences."""

    def __init__(self) -> None:
        self._entries: list[RepetitionEntry] = []
        self._occurrences: dict[PositionKey, list[int]] = {}

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def mutual_entry_plies(self) -> int | None:
        return self._entries[-1].mutual_entry_plies if self._entries else None

    def append(self, entry: RepetitionEntry) -> None:
        self._occurrences.setdefault(entry.key, []).append(len(self._entries))
        self._entries.append(entry)

    def occurrences(self, key: PositionKey) -> tuple[int, ...]:
        return tuple(self._entries[index].ply for index in self._occurrences.get(key, ()))

    def truncate(self, ply: int) -> None:
        while self._entries and self._entries[-1].ply > ply:
            entry = self._entries.pop()
            indices = self._occurrences[entry.key]
            indices.pop()
            if not indices:
                del self._occurrences[entry.key]

    def continuous_checkers(self) -> frozenset[str] | None:
        """Return the checking sides on repetition, or None before repetition."""
        if not self._entries:
            return None
        indices = self._occurrences[self._entries[-1].key]
        if len(indices) < 4:
            return None

        seen = set()
        quiet = set()
        for index in range(indices[0] + 1, indices[3] + 1):
            entry = self._entries[index]
            if entry.mover is not None:
                seen.add(entry.mover)
                if not entry.gave_check:
                    quiet.add(entry.mover)
        return frozenset(seen - quiet)
