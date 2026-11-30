import unittest

from source.controller.match_clock import MatchClock
from source.engine.search_limits import build_search_limits


class SearchLimitsTest(unittest.TestCase):
    def test_main_time_uses_both_current_balances_and_the_current_side_budget(self):
        clock = MatchClock({"time_mode": "main_time"})
        clock.remaining_ms.update(black=45_125, white=9000)
        self.assertEqual(build_search_limits(clock, "black"),
                         ("go btime 45125 wtime 9000 byoyomi 0", 47_125, None))
        self.assertEqual(build_search_limits(clock, "white"),
                         ("go btime 45125 wtime 9000 byoyomi 0", 30_000, None))

    def test_byoyomi_uses_only_the_current_side_allowance(self):
        clock = MatchClock({"time_mode": "byoyomi", "black_byoyomi_ms": 1750,
                            "white_byoyomi_ms": 35_500, "lose_on_time": True})
        self.assertEqual(build_search_limits(clock, "black"),
                         ("go btime 0 wtime 0 byoyomi 1750", 30_000, None))
        self.assertEqual(build_search_limits(clock, "white"),
                         ("go btime 0 wtime 0 byoyomi 35500", 37_500, None))

    def test_fischer_uses_balances_before_increment_and_preserves_zero_black(self):
        clock = MatchClock({"time_mode": "increment", "black_increment_ms": 0,
                            "white_increment_ms": 3000})
        self.assertEqual(build_search_limits(clock, "white"),
                         ("go btime 0 wtime 0 binc 0 winc 3000", 30_000, None))
        clock.remaining_ms["white"] = 35_000
        self.assertEqual(build_search_limits(clock, "white"),
                         ("go btime 0 wtime 35000 binc 0 winc 3000", 40_000, None))
        self.assertEqual(clock.remaining_ms["white"], 35_000)

    def test_unlimited_time_keeps_depth_one(self):
        for clock in (None, MatchClock({"time_mode": "none"})):
            self.assertEqual(build_search_limits(clock, "black"), ("go depth 1", 30_000, None))

    def test_zero_budget_fallback_has_a_reason_when_time_losses_are_disabled(self):
        for mode in ("main_time", "byoyomi", "increment"):
            with self.subTest(mode=mode):
                go, timeout_ms, reason = build_search_limits(MatchClock({"time_mode": mode}), "black")
                self.assertEqual((go, timeout_ms), ("go depth 1", 30_000))
                self.assertIn("使用可能時間が0ms", reason)
                self.assertIn("時間切れ負けが無効", reason)

    def test_zero_budget_with_time_losses_enabled_keeps_the_requested_time_mode(self):
        for mode, options in (
            ("main_time", "byoyomi 0"), ("byoyomi", "byoyomi 0"), ("increment", "binc 0 winc 0"),
        ):
            with self.subTest(mode=mode):
                clock = MatchClock({"time_mode": mode, "lose_on_time": True})
                self.assertEqual(build_search_limits(clock, "black"),
                                 (f"go btime 0 wtime 0 {options}", 30_000, None))
