import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_main_window, destroy_widgets
from source.controller.game_controller import GameController
from source.controller.match_clock import MatchClock
from source.controller.match_controller import GameState
from source.core.move import Move
from source.gui.main_window import MainWindow
from source.gui.match_setting_dialog import MatchSettingDialog


BLACK_KING = Move(None, "6f", drop_piece="K")
WHITE_KING = Move(None, "6a", drop_piece="K")
BLACK_GOLD = Move(None, "5f", drop_piece="G")


class MatchClockTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.monotonic = Mock(return_value=0.0)
        clock_time = patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=self.monotonic))
        clock_time.start()
        self.addCleanup(clock_time.stop)

    def new_match(self, time_mode, **settings):
        self.monotonic.return_value = 0.0
        controller = GameController(Mock(spec=[]))
        controller.new_game_from_settings({"time_mode": time_mode, **settings})
        return controller, controller.match_clock

    def test_default_clock_repeats_short_turns_without_carry(self):
        for step_ns in (900_000, 4_000_000, 4_900_000):
            with self.subTest(step_ns=step_ns):
                clock = MatchClock({"time_mode": "main_time", "main_time_min": 1})
                for turn in range(100):
                    self.monotonic.return_value = (10_000_000_000 + turn * step_ns) / 1e9
                    clock.start_turn("black")
                    self.monotonic.return_value = (10_000_000_000 + (turn + 1) * step_ns) / 1e9
                    self.assertEqual(clock.finish_turn("black").elapsed_ms, step_ns // 1_000_000)
                self.assertEqual(clock.remaining_ms["black"], 60_000 - 100 * (step_ns // 1_000_000))

    def test_paced_and_plain_turns_use_the_same_receipt_and_charge_validation(self):
        for paced in (False, True):
            with self.subTest(paced=paced):
                clock = MatchClock({"time_mode": "increment", "increment_ms": 125, "lose_on_time": True})
                self.monotonic.return_value = 10.0
                clock.start_turn("black", now=self.monotonic if paced else None)
                self.monotonic.return_value = 11.0
                self.assertIsNone(clock.received_elapsed_ms(9_999_999_999, delivered=True))
                self.assertIsNone(clock.received_elapsed_ms(11_000_000_001, delivered=True))
                self.assertEqual(clock.received_elapsed_ms(10_124_900_000), 124)
                self.assertEqual(clock.received_elapsed_ms(10_124_900_000, delivered=True), 124)
                self.monotonic.return_value = 11.0001
                result = clock.finish_turn("black")
                self.assertEqual(result.elapsed_ms, 125)
                self.assertFalse(result.timed_out)
                self.assertEqual(clock.remaining_ms["black"], 0)

    def test_initial_balance_depends_only_on_the_selected_mode(self):
        for mode, balances in (
            ("main_time", {"black": 3_720_000, "white": 3_780_000}),
            ("increment", {"black": 3_720_000, "white": 3_780_000}),
            ("byoyomi", {"black": 0, "white": 0}),
            ("none", {"black": 0, "white": 0}),
        ):
            for white_byoyomi_ms in (0, 5000):
                with self.subTest(mode=mode, white_byoyomi_ms=white_byoyomi_ms):
                    clock = MatchClock({
                        "time_mode": mode, "main_time_hour": 1, "main_time_min": 2,
                        "white_main_time_min": 3, "byoyomi_sec": 4,
                        "white_byoyomi_ms": white_byoyomi_ms, "increment_sec": 2,
                        "white_increment_ms": 0,
                    })
                    self.assertEqual(clock.remaining_ms, balances)
                    self.assertEqual(clock.byoyomi_ms, {"black": 4000, "white": white_byoyomi_ms})
                    self.assertEqual(clock.increment_ms, {"black": 2000, "white": 0})

    def test_fischer_uses_the_increment_from_the_first_turn(self):
        clock = MatchClock({
            "time_mode": "increment", "lose_on_time": True, "white_main_time_min": 1,
            "black_increment_ms": 500, "white_increment_ms": 250,
        })
        self.assertEqual(clock.visible_remaining_ms("black"), 0)
        clock.start_turn("black")
        self.assertEqual(clock.visible_remaining_ms("black"), 500)
        self.assertEqual(clock.turn_budget_ms("black"), 500)
        self.assertEqual(clock.remaining_ms["black"], 0)
        self.monotonic.return_value = 0.125
        self.assertFalse(clock.finish_turn("black").timed_out)
        self.assertEqual(clock.remaining_ms["black"], 375)
        clock.finish_turn("black")
        self.assertEqual(clock.remaining_ms["black"], 375)

        clock.start_turn("white")
        self.assertEqual(clock.visible_remaining_ms("white"), 60_250)
        self.monotonic.return_value = 0.625
        clock.finish_turn("white")
        self.assertEqual(clock.remaining_ms["white"], 59_750)
        clock.start_turn("black")
        self.assertEqual(clock.visible_remaining_ms("black"), 875)

    def test_exact_budget_is_legal_even_at_zero(self):
        for mode, budget in (("main_time", 0), ("byoyomi", 125), ("increment", 125)):
            with self.subTest(mode=mode):
                controller, clock = self.new_match(
                    mode, lose_on_time=True, black_byoyomi_ms=budget, black_increment_ms=budget,
                )
                self.monotonic.return_value = budget / 1000
                self.assertEqual(clock.visible_remaining_ms("black"), 0)
                self.assertFalse(controller.check_timeout())
                self.assertTrue(controller.submit_human_move(BLACK_KING))
                self.assertEqual(clock.current_side, "white")
                self.assertEqual(clock.remaining_ms["black"], 0)

    def test_zero_byoyomi_budget_expires_after_one_millisecond(self):
        controller, clock = self.new_match("byoyomi", lose_on_time=True, white_byoyomi_ms=250)
        self.assertEqual(clock.visible_remaining_ms("black"), 0)
        self.assertFalse(controller.check_timeout())
        self.monotonic.return_value = 0.001
        self.assertTrue(controller.check_timeout())
        self.assertEqual(clock.visible_remaining_ms("white"), 250)

    def test_over_budget_move_is_legal_when_time_losses_are_disabled(self):
        for mode in ("main_time", "byoyomi", "increment", "none"):
            with self.subTest(mode=mode):
                controller, clock = self.new_match(
                    mode, lose_on_time=(mode == "none"), byoyomi_ms=125, increment_ms=125,
                )
                self.monotonic.return_value = 1.0
                self.assertEqual(clock.visible_remaining_ms("black"), None if mode == "none" else 0)
                self.assertFalse(controller.check_timeout())
                self.assertTrue(controller.submit_human_move(BLACK_KING))
                self.assertEqual(clock.remaining_ms["black"], 0)

                self.monotonic.return_value = 1.0625
                self.assertTrue(controller.submit_human_move(WHITE_KING))
                expected = {"main_time": 0, "byoyomi": 125, "increment": 125, "none": None}
                self.assertEqual(clock.visible_remaining_ms("black"), expected[mode])

    def test_all_timeout_paths_leave_the_same_display_and_board(self):
        window = MainWindow()
        self.addCleanup(destroy_main_window, window)
        self.addCleanup(window.close)
        window.clock_timer.stop()
        for mode, budget, other_display in (
            ("main_time", 60_000, "01:00"),
            ("byoyomi", 125, "750ms"),
            ("increment", 60_125, "01:00"),
        ):
            for detector in ("timer", "before validation", "during validation"):
                with self.subTest(mode=mode, detector=detector):
                    self.monotonic.return_value = 0.0
                    controller = window.controller
                    controller.new_game_from_settings({
                        "time_mode": mode, "lose_on_time": True,
                        "black_main_time_min": 1, "white_main_time_min": 1,
                        "black_byoyomi_ms": budget, "white_byoyomi_ms": 750,
                        "black_increment_ms": 125, "white_increment_ms": 750,
                    })
                    initial_board = controller.position.get_board().copy()
                    expiry = (budget + 1) / 1000
                    if detector == "during validation":
                        apply_move = controller.position.do_move

                        def apply_after_deadline(move):
                            applied = apply_move(move)
                            self.assertTrue(applied)
                            self.monotonic.return_value = expiry
                            return applied

                        self.monotonic.return_value = budget / 1000
                        with patch.object(controller.position, "do_move", side_effect=apply_after_deadline):
                            self.assertFalse(controller.submit_human_move(BLACK_KING))
                    else:
                        self.monotonic.return_value = expiry
                        if detector == "before validation":
                            self.assertFalse(controller.submit_human_move(BLACK_KING))
                    window._update_clock_label()
                    self.assertTrue(controller.is_ended())
                    self.assertIn("後手 の勝ち", window.status_label.text())
                    self.assertEqual(window.clock_label.text(), f"先手: 0ms / 後手: {other_display}")
                    self.assertEqual(controller.match_clock.remaining_ms["black"], 0)
                    self.assertIsNone(controller.match_clock.turn_started_at)
                    self.assertEqual(controller.position.get_board(), initial_board)
                    self.assertEqual(controller.position.get_move_history(), [])
                    self.assertEqual(controller.position.get_side_to_move(), "black")
                    self.assertEqual(window.move_list_widget.count(), 0)
                    self.monotonic.return_value = 10.0
                    window._update_clock_label()
                    self.assertEqual(window.clock_label.text(), f"先手: 0ms / 後手: {other_display}")

    def test_repeated_undo_restores_both_banks_to_the_previous_ply(self):
        for mode in ("main_time", "increment"):
            with self.subTest(mode=mode):
                controller, clock = self.new_match(
                    mode, lose_on_time=True, black_main_time_min=1, white_main_time_min=2,
                    black_increment_ms=500, white_increment_ms=750,
                )
                black_increment = 500 if mode == "increment" else 0
                white_increment = 750 if mode == "increment" else 0
                after_black = 60_000 + black_increment - 125
                after_white = 120_000 + white_increment - 250
                for now, move in ((0.125, BLACK_KING), (0.375, WHITE_KING), (0.5, BLACK_GOLD)):
                    self.monotonic.return_value = now
                    self.assertTrue(controller.submit_human_move(move))

                self.monotonic.return_value = 1.0
                controller.undo_move()
                self.assertEqual(clock.remaining_ms, {"black": after_black, "white": after_white})
                self.assertEqual(clock.visible_remaining_ms("black"), after_black + black_increment)
                self.assertEqual(controller.position.get_move_history(), [BLACK_KING, WHITE_KING])
                controller.undo_move()
                self.assertEqual(clock.remaining_ms, {"black": after_black, "white": 120_000})
                self.assertEqual(controller.position.get_move_history(), [BLACK_KING])
                controller.undo_move()
                self.assertEqual(clock.remaining_ms, {"black": 60_000, "white": 120_000})
                self.assertEqual(clock.visible_remaining_ms("black"), 60_000 + black_increment)
                self.assertEqual(controller.position.get_move_history(), [])

    def test_undo_after_byoyomi_timeout_restores_both_seats_allowances(self):
        controller, clock = self.new_match(
            "byoyomi", lose_on_time=True, black_byoyomi_ms=250, white_byoyomi_ms=500,
        )
        self.monotonic.return_value = 0.125
        self.assertTrue(controller.submit_human_move(BLACK_KING))
        self.monotonic.return_value = 0.25
        self.assertTrue(controller.submit_human_move(WHITE_KING))
        self.monotonic.return_value = 0.625
        self.assertTrue(controller.check_timeout())
        self.assertEqual(clock.visible_remaining_ms("black"), 0)
        controller.undo_move()
        self.assertEqual(controller.match_controller.state, GameState.WAIT_HUMAN)
        self.assertEqual(controller.position.get_move_history(), [BLACK_KING])
        self.assertEqual(clock.current_side, "white")
        self.assertEqual(clock.visible_remaining_ms("white"), 500)
        self.assertEqual(clock.visible_remaining_ms("black"), 250)
        self.assertEqual(clock.remaining_ms, {"black": 0, "white": 0})

    def test_rejected_undo_leaves_the_same_turn_running(self):
        controller, clock = self.new_match("increment", lose_on_time=True, increment_ms=1000)
        self.monotonic.return_value = 0.25
        controller.undo_move()
        self.monotonic.return_value = 0.375
        self.assertEqual(clock.turn_started_at, 0.0)
        self.assertEqual(clock.visible_remaining_ms("black"), 625)

    def test_interruption_keeps_committed_clock_values_and_undo_history(self):
        for mode, elapsed_display, stopped_display, white_budget in (
            ("main_time", 59_625, 59_875, 60_000),
            ("byoyomi", 250, 500, 750),
            ("increment", 60_625, 60_375, 60_750),
        ):
            with self.subTest(mode=mode):
                controller, clock = self.new_match(
                    mode, main_time_min=1, black_byoyomi_ms=500, white_byoyomi_ms=750,
                    black_increment_ms=500, white_increment_ms=750, lose_on_time=True,
                )
                match = controller.match_controller
                self.monotonic.return_value = 0.125
                self.assertTrue(controller.submit_human_move(BLACK_KING))
                before_white = clock.snapshot_remaining()
                self.monotonic.return_value = 0.25
                self.assertTrue(controller.submit_human_move(WHITE_KING))
                before_interrupt = clock.snapshot_remaining()
                clock_history = match._clock_history.copy()
                board = match.position.get_board().copy()
                hands = match.position.get_hands()
                match_id = match._match_id
                self.monotonic.return_value = 0.5
                self.assertEqual(clock.visible_remaining_ms("black"), elapsed_display)
                controller.interrupt_match()
                self.assertTrue(match.is_ended())
                self.assertIsNone(clock.turn_started_at)
                self.monotonic.return_value = 10.0
                self.assertEqual(clock.visible_remaining_ms("black"), stopped_display)
                self.assertEqual(clock.remaining_ms, before_interrupt)
                self.assertEqual(match._clock_history, clock_history)
                self.assertEqual(match.position.get_move_history(), [BLACK_KING, WHITE_KING])
                self.assertEqual(match.position.get_board(), board)
                self.assertEqual(match.position.get_hands(), hands)
                controller.undo_move()
                self.assertGreater(match._match_id, match_id)
                self.assertEqual(match.position.get_move_history(), [BLACK_KING])
                self.assertEqual(clock.remaining_ms, before_white)
                self.assertEqual(clock.current_side, "white")
                self.assertEqual(clock.visible_remaining_ms("white"), white_budget)

    def test_settings_keep_initial_time_and_increment_independent(self):
        dialog = MatchSettingDialog()
        self.addCleanup(destroy_widgets, dialog)
        self.addCleanup(dialog.close)
        self.assertEqual(MatchClock(dialog.get_settings()).remaining_ms, {"black": 600_000, "white": 600_000})
        time = dialog.time_settings
        time.load_settings({
            "time_mode": "increment", "main_time_common": False, "white_main_time_min": 2,
            "increment_common": True, "increment_sec": 3,
        })
        self.assertTrue(time.common_check.isEnabled())
        self.assertFalse(time.common_check.isChecked())
        self.assertTrue(time._rows["main_time", "black"][0].isEnabled())
        self.assertTrue(time._rows["increment", "white"][0].isEnabled())
        self.assertFalse(time._rows["byoyomi", "common"][0].isEnabled())
        clock = MatchClock(dialog.get_settings())
        self.assertEqual(clock.remaining_ms, {"black": 0, "white": 120_000})
        self.assertEqual(clock.increment_ms, {"black": 3000, "white": 3000})

        time.mode_combo.setCurrentIndex(time.mode_combo.findData("none"))
        self.assertFalse(time.common_check.isEnabled())
        self.assertFalse(time._rows["main_time", "black"][0].isEnabled())
        self.assertFalse(time._rows["increment", "white"][0].isEnabled())
