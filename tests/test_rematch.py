import unittest
from unittest.mock import Mock

from PySide6.QtWidgets import QApplication, QDialog

from qt_test_support import destroy_main_window, destroy_widgets
from source.controller.end_settings import Adjudication, EndSettings
from source.controller.match_controller import EndReason, MatchOutcome
from source.core.move import Move
from source.gui.main_window import MainWindow
from source.gui.match_setting_dialog import MatchSettingDialog
from source.controller.game_controller import AIPlayer
from source.engine.search_limits import SearchMode, SearchSettings

from test_impasse import contested_position
from test_repetition import new_match, play


class AdjudicationTest(unittest.TestCase):
    def test_both_conditions_offer_five_methods(self):
        for reason in (EndReason.REPETITION, EndReason.MUTUAL_ENTRY):
            for method in Adjudication:
                with self.subTest(reason=reason, method=method):
                    match = new_match(contested_position(8))
                    match.new_game(match.position, end_settings=EndSettings(
                        mutual_entry_enabled=True, impasse_scoring_enabled=True,
                        repetition_adjudication=method, mutual_entry_adjudication=method,
                    ))
                    match._adjudicate(reason, method)
                    expected = {
                        Adjudication.BLACK_LOSES: MatchOutcome.WHITE_WIN,
                        Adjudication.WHITE_LOSES: MatchOutcome.BLACK_WIN,
                        Adjudication.IMPASSE: MatchOutcome.BLACK_WIN,
                    }.get(method, MatchOutcome.DRAW)
                    self.assertEqual(match.result.reason, reason)
                    self.assertEqual(match.result.adjudication, method)
                    self.assertEqual(match.result.outcome, expected)
                    match.on_game_over.assert_called_once_with(expected.value)

    def test_repetition_can_score_without_mutual_entry(self):
        position = contested_position(8)
        position.board["6f"] = position.board["6b"]
        position.board["6b"] = None
        match = new_match(position)
        match.new_game(position, end_settings=EndSettings(
            impasse_scoring_enabled=True, repetition_adjudication=Adjudication.IMPASSE,
        ))
        play(match, "6f5f 1e2e 5f6f 2e1e".split() * 3)
        self.assertEqual(match.result.reason, EndReason.REPETITION)
        self.assertEqual(match.result.impasse.points.black, 17)
        self.assertEqual(match.result.outcome, MatchOutcome.BLACK_WIN)


class RematchGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.addCleanup(destroy_main_window, self.window)
        self.addCleanup(self.window.close)
        self.controller = self.window.controller
        self.match = self.controller.match_controller

    def start_checkpoint(self, *, method=Adjudication.RESTART, automatic=False, **other):
        settings = {
            "mutual_entry_enabled": True, "mutual_entry_plies": 1,
            "mutual_entry_adjudication": method, "automatic_restart": automatic,
        } | other
        self.controller._request_new_game(settings, contested_position())

    def finish(self):
        self.assertTrue(self.match.submit_move(Move("6b", "5b")))
        self.assertTrue(self.match.is_ended())
        self.assertTrue(self.controller.rematch_pending)
        return self.controller._pending_rematch

    def test_dialog_start_and_disabled_input_preservation(self):
        dialog = MatchSettingDialog()
        self.addCleanup(destroy_widgets, dialog)
        self.addCleanup(dialog.close)
        self.assertIs(dialog.get_settings()["repetition_adjudication"], Adjudication.RESTART)
        dialog.mutual_entry_check.setChecked(True)
        dialog.mutual_entry_plies_edit.setText("10001")
        dialog.accept()
        self.assertIn("1〜10000", dialog.end_error_label.text())
        dialog.mutual_entry_check.setChecked(False)
        self.assertNotIn("mutual_entry_plies", dialog.get_settings())
        self.assertEqual(dialog.mutual_entry_plies_edit.text(), "10001")
        dialog.impasse_scoring_check.setChecked(True)
        combo = dialog.repetition_adjudication_combo
        combo.setCurrentIndex(combo.findData(Adjudication.IMPASSE))
        dialog.impasse_scoring_check.setChecked(False)
        self.assertIs(combo.currentData(), Adjudication.IMPASSE)
        self.assertFalse(combo.model().item(combo.currentIndex()).isEnabled())
        self.assertFalse(dialog.restart_mode_combo.isEnabled())
        dialog.accept()
        self.assertIn("点数判定", dialog.end_error_label.text())
        dialog.impasse_scoring_check.setChecked(True)
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.controller.new_game_from_settings(dialog.get_settings())
        self.assertIs(self.match.end_settings.repetition_adjudication, Adjudication.IMPASSE)

    def test_confirmation_cancel_then_undo_then_confirm(self):
        self.start_checkpoint()
        confirm = Mock(side_effect=[False, True])
        self.controller._confirm_rematch = confirm
        first = self.finish()
        result = self.match.result
        self.app.processEvents()
        self.assertFalse(self.controller.rematch_pending)
        self.assertIs(self.match.result, result)
        self.assertEqual(self.controller.finished_matches, ())
        self.controller._on_game_over("draw")
        self.assertFalse(self.controller.rematch_pending)
        self.controller.undo_move()
        second = self.finish()
        self.assertNotEqual(first.match_id, second.match_id)
        self.controller._process_rematch(first)
        self.app.processEvents()
        self.assertEqual(confirm.call_count, 2)
        self.assertEqual(self.match.position.phase, "配置")
        self.assertFalse(self.match.position.move_history)
        record, = self.controller.finished_matches
        self.assertEqual(record.match_id, second.match_id)
        self.assertEqual(record.moves, (Move("6b", "5b"),))
        self.assertEqual(record.plies, 1)
        self.assertEqual(record.result.outcome, MatchOutcome.DRAW)
        self.controller.undo_move()
        self.assertEqual(self.controller.finished_matches, (record,))

    def test_invalid_settings_keep_reservation(self):
        self.start_checkpoint(automatic=True)
        request = self.finish()
        with self.assertRaises(ValueError):
            self.controller.new_game_from_settings({"automatic_restart": 1})
        self.assertIs(self.controller._pending_rematch, request)
        self.window.interrupt_match_action.trigger()
        self.app.processEvents()
        self.assertFalse(self.controller.rematch_pending)
        self.assertEqual(self.match.result.reason, EndReason.MUTUAL_ENTRY)
        self.assertEqual(self.controller._automatic_restarts, 0)

    def test_unavailable_undo_leaves_reservation(self):
        self.start_checkpoint(automatic=True)
        self.match._adjudicate(EndReason.MUTUAL_ENTRY, Adjudication.RESTART)
        request = self.controller._pending_rematch
        self.controller.undo_move()
        self.assertIs(self.controller._pending_rematch, request)
        self.controller.interrupt_match()

    def test_new_game_or_close_invalidates_queued_start(self):
        for operation in ("new", "close"):
            with self.subTest(operation=operation):
                self.start_checkpoint(automatic=True)
                request = self.finish()
                if operation == "new":
                    self.controller.new_game_from_settings({})
                else:
                    self.window.close()
                self.controller._process_rematch(request)
                self.app.processEvents()
                self.assertEqual(self.controller.finished_matches, ())
                self.assertFalse(self.controller.rematch_pending)

    def test_swap_settings_and_reset_clock(self):
        for mode in ("main_time", "byoyomi", "increment"):
            with self.subTest(mode=mode):
                self.start_checkpoint(
                    method=Adjudication.SWAP, automatic=True, time_mode=mode,
                    black_name="player A", white_name="player B",
                    black_engine_path="player-A-engine", white_engine_path="player-B-engine",
                    black_main_time_min=2, main_time_min=7,
                    black_byoyomi_ms=300, white_byoyomi_ms=600,
                    black_increment_ms=150, white_increment_ms=200,
                    repetition_adjudication=Adjudication.BLACK_LOSES,
                )
                self.finish()
                self.app.processEvents()
                settings = self.controller._match_settings
                self.assertEqual((settings["black_name"], settings["white_name"]), ("player B", "player A"))
                self.assertEqual(settings["black_engine_path"], "player-B-engine")
                self.assertNotIn("black_main_time_min", settings)
                self.assertEqual(settings["white_main_time_min"], 2)
                clock = self.match.match_clock
                self.assertEqual(clock.byoyomi_ms, {"black": 600, "white": 300})
                self.assertEqual(clock.increment_ms, {"black": 200, "white": 150})
                if mode != "byoyomi":
                    self.assertEqual(clock.snapshot_remaining(), {"black": 420000, "white": 120000})
                self.assertIs(self.match.end_settings.repetition_adjudication, Adjudication.BLACK_LOSES)
                record, = self.controller.finished_matches
                self.assertEqual(record.settings["black_name"], "player A")
                with self.assertRaises(TypeError):
                    record.settings["black_name"] = "changed"

    def test_cancel_while_confirmation_open_invalidates_yes(self):
        self.start_checkpoint()
        def confirm(*args):
            self.controller.undo_move()
            return True
        self.controller._confirm_rematch = confirm
        self.finish()
        self.app.processEvents()
        self.assertEqual(self.controller.finished_matches, ())
        self.assertIsNone(self.match.result)
        self.assertFalse(self.match.position.move_history)

    def test_human_ai_swap_keeps_fixed_search_with_the_player(self):
        from unittest.mock import patch

        search = SearchSettings(SearchMode.NODES, 320)
        with patch.object(AIPlayer, "start_engine"):
            self.start_checkpoint(
                method=Adjudication.SWAP, automatic=True, black_player="Human", white_player="AI",
                white_engine_path="mock-engine.exe", white_search_settings=search,
            )
            # Complete the artificial preparation and let the human reach the threshold.
            self.match.complete_preparation()
            self.finish()
            self.controller._engines.clear()
            self.controller._continue_after_reap()
            self.app.processEvents()
            self.assertFalse(self.controller.black_player.is_human)
            self.assertTrue(self.controller.white_player.is_human)
            self.assertEqual(self.controller.black_player.search_settings, search)
            self.assertEqual(self.controller.black_player.engine_path, "mock-engine.exe")
            self.assertNotIn("white_search_settings", self.controller._match_settings)
            self.controller._engines.clear()
