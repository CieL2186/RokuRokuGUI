from dataclasses import FrozenInstanceError
import unittest

from source.controller.match_clock import MatchClock
from source.engine.search_limits import SearchMode, SearchSettings, build_search_limits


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
                self.assertEqual((go, timeout_ms), ("go movetime 300", 30_000))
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

    def test_fixed_limits_are_independent_of_the_match_clock(self):
        for mode, value, watchdog, command, timeout in (
            (SearchMode.DEPTH, 4, None, "go depth 4", 3_600_000),
            (SearchMode.NODES, 372_000, 86_400_000, "go nodes 372000", 86_400_000),
            (SearchMode.MOVETIME, 300, None, "go movetime 300", 30_000),
            (SearchMode.MOVETIME, 86_400_000, None, "go movetime 86400000", 86_402_000),
        ):
            with self.subTest(mode=mode, value=value):
                settings = SearchSettings(mode, value, watchdog)
                for clock in (None, MatchClock({"time_mode": "byoyomi", "byoyomi_ms": 50, "lose_on_time": True})):
                    self.assertEqual(build_search_limits(clock, "white", settings), (command, timeout, None))

    def test_explicit_clock_mode_requires_a_timed_match(self):
        settings = SearchSettings(SearchMode.CLOCK)
        with self.assertRaises(ValueError):
            build_search_limits(MatchClock({"time_mode": "none"}), "black", settings)
        clock = MatchClock({"time_mode": "increment", "white_increment_ms": 300})
        self.assertEqual(build_search_limits(clock, "white", settings),
                         ("go btime 0 wtime 0 binc 0 winc 300", 30_000, None))

    def test_search_settings_validate_bounds_and_reject_non_integer_values(self):
        for mode, maximum in ((SearchMode.DEPTH, 245), (SearchMode.NODES, 2_147_483_647),
                              (SearchMode.MOVETIME, 86_400_000)):
            with self.subTest(mode=mode):
                self.assertEqual(SearchSettings(mode, 1).value, 1)
                self.assertEqual(SearchSettings(mode, maximum).value, maximum)
                for invalid in (None, 0, -1, maximum + 1, True, 1.0, "1"):
                    with self.subTest(invalid=invalid):
                        with self.assertRaises(ValueError):
                            SearchSettings(mode, invalid)

        for args in (("depth", 4), (SearchMode.CLOCK, 1), (SearchMode.CLOCK, None, 60_000),
                     (SearchMode.MOVETIME, 300, 60_000)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                SearchSettings(*args)
        for invalid in (59_999, 86_400_001, True, 60_000.0, "60000"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                SearchSettings(SearchMode.NODES, 372_000, invalid)
        self.assertEqual(SearchSettings(SearchMode.NODES, 372_000, 60_000).response_limit_ms, 60_000)

    def test_search_settings_are_immutable(self):
        settings = SearchSettings(SearchMode.NODES, 372_000)
        with self.assertRaises(FrozenInstanceError):
            settings.value = 1
