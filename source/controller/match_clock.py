from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass


Side = str


@dataclass
class ClockResult:
    timed_out: bool
    elapsed_ms: int


class MatchClock:
    def __init__(self, settings: dict[str, object], *, now: Callable[[], float] | None = None) -> None:
        self.time_mode = str(settings.get("time_mode", "none"))
        self._now = now

        # =========================
        # 持ち時間：先手・後手別
        # =========================
        black_hour = int(settings.get("black_main_time_hour", settings.get("main_time_hour", 0)))
        black_min = int(settings.get("black_main_time_min", settings.get("main_time_min", 0)))

        white_hour = int(settings.get("white_main_time_hour", settings.get("main_time_hour", 0)))
        white_min = int(settings.get("white_main_time_min", settings.get("main_time_min", 0)))

        black_main_ms = (black_hour * 60 + black_min) * 60 * 1000
        white_main_ms = (white_hour * 60 + white_min) * 60 * 1000
        self.initial_main_ms = (black_main_ms, white_main_ms)

        # =========================
        # 秒読み：先手・後手別
        # =========================
        self.byoyomi_ms: dict[Side, int] = {
            "black": self._read_byoyomi_ms(settings, "black"),
            "white": self._read_byoyomi_ms(settings, "white"),
        }

        # =========================
        # 1手ごとの加算：先手・後手別
        # =========================
        self.increment_ms: dict[Side, int] = {
            "black": self._read_increment_ms(settings, "black"),
            "white": self._read_increment_ms(settings, "white"),
        }
        self.lose_on_time = bool(settings.get("lose_on_time", False))

        # =========================
        # 手番の加算前の残高
        # =========================
        if self.time_mode in ("main_time", "increment"):
            self.remaining_ms: dict[Side, int] = {
                "black": black_main_ms,
                "white": white_main_ms,
            }

        else:
            self.remaining_ms = {
                "black": 0,
                "white": 0,
            }

        self.current_side: Side | None = None
        self.turn_started_at: float | None = None
        self._turn_now: Callable[[], float] | None = None
        self._timed_out_side: Side | None = None
        self._frozen_elapsed_ms: int | None = None
        self._elapsed_before_segment_ns = 0
        self._paused = False
        self.turn_resumed = False

    def _read_increment_ms(self, settings: dict[str, object], side: Side) -> int:
        ms_key = f"{side}_increment_ms"
        sec_key = f"{side}_increment_sec"

        # 新形式：GUIから直接msで来る
        if ms_key in settings:
            return max(int(settings.get(ms_key, 0)), 0)

        # 互換用：共通ms
        if "increment_ms" in settings:
            return max(int(settings.get("increment_ms", 0)), 0)

        # 旧形式：秒単位
        return max(int(settings.get(sec_key, settings.get("increment_sec", 0))) * 1000, 0)

    def _read_byoyomi_ms(self, settings: dict[str, object], side: Side) -> int:
        ms_key = f"{side}_byoyomi_ms"
        sec_key = f"{side}_byoyomi_sec"

        # 新形式：GUIから直接msで来る
        if ms_key in settings:
            return max(int(settings.get(ms_key, 0)), 0)

        # 互換用：共通ms
        if "byoyomi_ms" in settings:
            return max(int(settings.get("byoyomi_ms", 0)), 0)

        # 旧形式：秒単位
        return max(int(settings.get(sec_key, settings.get("byoyomi_sec", 0))) * 1000, 0)

    def start_turn(self, side: Side, *, started_at: float | None = None,
                   now: Callable[[], float] | None = None) -> None:
        self._timed_out_side = None
        self._frozen_elapsed_ms = None
        self._elapsed_before_segment_ns = 0
        self._paused = False
        self.turn_resumed = False
        self.current_side = side
        self._turn_now = now or self._now
        self.turn_started_at = (self._turn_now or time.monotonic)() if started_at is None else started_at

    def received_elapsed_ms(self, monotonic_ns: int, perf_counter_ns: int, *, delivered=False) -> int | None:
        """Use the clock of this turn, including any segments before a pause."""
        if self.turn_started_at is None or self._frozen_elapsed_ms is not None:
            return None
        if self._turn_now is None:
            received = monotonic_ns / 1e9
            now = time.monotonic()
        elif self._turn_now is getattr(time, "perf_counter", None):
            received = perf_counter_ns / 1e9
            now = self._turn_now()
        else:
            return None
        if self.turn_started_at <= received <= now:
            elapsed_ns = self._elapsed_ns(received)
            if delivered:
                # Exclude queue latency only. Legality checks still run on the clock.
                self._elapsed_before_segment_ns = elapsed_ns
                self.turn_started_at = now
            return elapsed_ns // 1_000_000
        return None

    def elapsed_ms(self, *, now: float | None = None) -> int:
        if self._frozen_elapsed_ms is not None:
            return self._frozen_elapsed_ms
        return self._elapsed_ns(now) // 1_000_000

    def _elapsed_ns(self, now: float | None = None) -> int:
        if self.turn_started_at is None or self._paused:
            return self._elapsed_before_segment_ns
        if now is None:
            now = (self._turn_now or time.monotonic)()
        # Convert timestamps before subtraction, and keep fractional milliseconds across segments.
        segment_ns = round(now * 1_000_000_000) - round(self.turn_started_at * 1_000_000_000)
        return self._elapsed_before_segment_ns + max(0, segment_ns)

    def pause_current_turn(self, *, now: float | None = None) -> bool:
        """Freeze a running turn if the sampled time is still within its budget."""
        if self.current_side is None or self._paused or self._frozen_elapsed_ms is not None:
            return False
        elapsed_ns = self._elapsed_ns(now)
        if self.is_current_turn_timeout(elapsed_ms=elapsed_ns // 1_000_000):
            return False
        self._elapsed_before_segment_ns = elapsed_ns
        self._paused = True
        return True

    def resume_current_turn(self, *, now: float | None = None) -> None:
        if self._paused:
            self.turn_started_at = (self._turn_now or time.monotonic)() if now is None else now
            self._paused = False
            self.turn_resumed = True

    def freeze_current_turn(self, elapsed_ms: int) -> None:
        self._frozen_elapsed_ms = elapsed_ms

    def finish_turn(self, side: Side) -> ClockResult:
        if self.current_side != side:
            return ClockResult(timed_out=False, elapsed_ms=0)

        elapsed = self.elapsed_ms()
        budget = self.turn_budget_ms(side)
        if self._is_timeout(budget, elapsed):
            # MatchController が着手を取り消した後で時間切れを確定する。
            return ClockResult(timed_out=True, elapsed_ms=elapsed)

        if budget is not None and self.time_mode in ("main_time", "increment"):
            self.remaining_ms[side] = max(0, budget - elapsed)

        self.stop_current_turn()
        return ClockResult(timed_out=False, elapsed_ms=elapsed)

    def turn_budget_ms(self, side: Side) -> int | None:
        """手番の開始時に使える時間。時間制限なしでは None。"""
        if self.time_mode == "main_time":
            return self.remaining_ms[side]
        if self.time_mode == "byoyomi":
            return self.byoyomi_ms[side]
        if self.time_mode == "increment":
            return self.remaining_ms[side] + self.increment_ms[side]
        return None

    def _is_timeout(self, budget: int | None, elapsed_ms: int) -> bool:
        return self.lose_on_time and budget is not None and elapsed_ms > budget

    def mark_timeout(self, side: Side) -> None:
        self.remaining_ms[side] = 0
        self._timed_out_side = side

    def snapshot_remaining(self) -> dict[Side, int]:
        return self.remaining_ms.copy()

    def restore_remaining(self, snapshot: dict[Side, int]) -> None:
        self.remaining_ms.update(snapshot)
        self._timed_out_side = None
        self.stop_current_turn()

    def display_text(self) -> str:
        black_text = self.side_display_text("black")
        white_text = self.side_display_text("white")
        return f"先手: {black_text} / 後手: {white_text}"

    def side_display_text(self, side: Side) -> str:
        if self.time_mode == "none":
            return "無制限"

        ms = self.visible_remaining_ms(side)

        if ms is None:
            return "無制限"

        return self._format_time(ms)

    def _format_time(self, ms: int) -> str:
        ms = max(0, ms)

        if ms < 1000:
            return f"{ms}ms"

        if ms < 10_000:
            return f"{ms / 1000:.1f}秒"

        total_sec = ms // 1000
        minute = total_sec // 60
        second = total_sec % 60

        return f"{minute:02d}:{second:02d}"

    def visible_remaining_ms(self, side: Side) -> int | None:
        budget = self.turn_budget_ms(side)
        if budget is None:
            return None
        if side == self._timed_out_side:
            return 0
        if side == self.current_side:
            return max(0, budget - self.elapsed_ms())
        if self.time_mode == "byoyomi":
            return budget
        return self.remaining_ms[side]

    def is_current_turn_timeout(self, *, elapsed_ms: int | None = None) -> bool:
        if self.current_side is None:
            return False
        if elapsed_ms is None:
            elapsed_ms = self.elapsed_ms()
        return self._is_timeout(self.turn_budget_ms(self.current_side), elapsed_ms)

    def stop_current_turn(self) -> None:
        self.current_side = None
        self.turn_started_at = None
        self._turn_now = None
        self._frozen_elapsed_ms = None
        self._elapsed_before_segment_ns = 0
        self._paused = False
        self.turn_resumed = False
