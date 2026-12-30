"""Clock diagnostics. Keep the timing source and the integer-ms policy observable separately."""
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

from source.controller.match_clock import MatchClock
from stability_worker import write


def controlled(out):
    rows = {}
    for step in (900_000, 4_000_000, 4_900_000, 15_625_000):
        for tick in (100, 15_625_000):
            ns = 0
            clock = MatchClock({"time_mode": "main_time", "main_time_min": 5},
                               now=lambda: (ns // tick * tick) / 1e9)
            charged = []
            for _ in range(100):
                clock.start_turn("black")
                ns += step
                charged.append(clock.finish_turn("black").elapsed_ms)
            rows[f"{step}/{tick}"] = dict(step_ns=step, tick_ns=tick, exact_ms=ns / 1e6,
                                           charged_ms=sum(charged), histogram=Counter(charged))
            if tick == 100:
                assert charged == [step // 1_000_000] * 100
    current = 10.0
    def now():
        return current

    with patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=now)):
        for mode in ("main_time", "byoyomi", "increment"):
            settings = dict(time_mode=mode, main_time_min=1 if mode == "main_time" else 0,
                            byoyomi_ms=125, increment_ms=125, lose_on_time=True)
            budget = 60_000 if mode == "main_time" else 125
            for offset in (-1_000_000, 0, 999_999, 1_000_000):
                clock = MatchClock(settings)
                current = 10.0
                clock.start_turn("black")
                stamp = 10_000_000_000 + budget * 1_000_000 + offset
                current = 100.0  # GUI deliberately receives this result much later.
                received = clock.received_elapsed_ms(stamp, delivered=True)
                result = clock.finish_turn("black")
                assert received == result.elapsed_ms == budget + offset // 1_000_000
                assert result.timed_out == (offset >= 1_000_000)
                rows[f"{mode}/{offset}"] = dict(received_ms=received, timeout=result.timed_out,
                                                  balance=clock.remaining_ms["black"])
            clock = MatchClock(settings)
            before = clock.snapshot_remaining()
            current = 10.0
            clock.start_turn("black")
            current = 10.0049
            assert clock.pause_current_turn()
            current = 12.0
            assert clock.elapsed_ms() == 4
            clock.resume_current_turn()
            current = 12.0049
            assert clock.finish_turn("black").elapsed_ms == 9
            if mode != "byoyomi":
                assert clock.remaining_ms["black"] == budget - 9
            clock.restore_remaining(before)
            assert clock.snapshot_remaining() == before
            rows[f"{mode}/pause"] = dict(charged_ms=9, restored=before)
    write(out / "controlled.json", rows)
    return dict(cases=len(rows), required=["controlled.json"])
