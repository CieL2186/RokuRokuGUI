from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import enumerate as threads
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QStyle, QStyleOptionComboBox

from qt_test_support import destroy_main_window, destroy_widgets, run_events_for, wait_for_qt
from source.controller.end_settings import Adjudication
from source.controller.match_controller import GameState
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.gui.ai_move_preferences import AI_MOVE_MIN_MS_KEY, load_ai_move_min_ms, store_ai_move_min_ms
from source.gui.main_window import MainWindow
from source.gui.match_setting_dialog import MatchSettingDialog
from test_ai_move_pacing import ManualTimer
from test_engine_communication import FIXTURE, PYTHON
from test_match_search import FIRST_MOVE


class AiMovePreferenceTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "isolated.ini"

    def preferences(self):
        return QSettings(str(self.path), QSettings.Format.IniFormat)

    def test_allowed_values_including_zero_and_unregistered_default(self):
        settings = self.preferences()
        self.assertEqual(load_ai_move_min_ms(settings), 1000)
        self.assertFalse(settings.contains(AI_MOVE_MIN_MS_KEY))
        settings.setValue("kifu/keep", "unchanged")
        for value in (0, 500, 1000, 2000, 3000):
            with self.subTest(value=value):
                store_ai_move_min_ms(settings, value)
                settings.sync()
                fresh = self.preferences()
                self.assertEqual(load_ai_move_min_ms(fresh), value)
                self.assertEqual(fresh.value("kifu/keep"), "unchanged")
                self.assertEqual(sorted(fresh.allKeys()), ["kifu/keep", AI_MOVE_MIN_MS_KEY])

    def test_reads_integer_strings_from_ini_and_defaults_invalid_text(self):
        for index, (raw, expected) in enumerate((("0", 0), ("2000", 2000), ("0500", 1000),
                                                 ("500.0", 1000), ("x", 1000), ("4000", 1000))):
            with self.subTest(raw=raw):
                path = self.path.with_name(f"raw-{index}.ini")
                path.write_text(f"[match]\naiMoveMinMs={raw}\n", encoding="utf-8")
                settings = QSettings(str(path), QSettings.Format.IniFormat)
                self.assertEqual(settings.value(AI_MOVE_MIN_MS_KEY), raw)
                self.assertEqual(load_ai_move_min_ms(settings), expected)

    def test_wrong_types_fall_back_and_invalid_values_cannot_be_saved(self):
        settings = self.preferences()
        for invalid in (False, True, None, 0.0, 500.0, -1, 800, [], [500], "500.0", "+500", ""):
            with self.subTest(invalid=invalid):
                settings.setValue(AI_MOVE_MIN_MS_KEY, invalid)
                self.assertEqual(load_ai_move_min_ms(settings), 1000)
                store_ai_move_min_ms(settings, 0)
                with self.assertRaises(ValueError):
                    store_ai_move_min_ms(settings, invalid)
                self.assertEqual(load_ai_move_min_ms(settings), 0)


class AiMoveSettingsDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_options_fit_and_keyboard_selection_maps_to_each_value(self):
        dialog = MatchSettingDialog()
        self.addCleanup(destroy_widgets, dialog)
        self.addCleanup(dialog.close)
        dialog.show()
        combo = dialog.ai_move_min_combo
        label = dialog.ai_move_min_label
        self.assertEqual(combo.parentWidget().title(), "対局オプション")
        self.assertIs(label.buddy(), combo)
        self.assertEqual(combo.currentData(), 1000)
        self.assertEqual(combo.count(), 5)
        for text in ("手番開始", "探索が早く", "探索条件", "対局時計", "待機なし"):
            self.assertIn(text, combo.toolTip())
        dialog.tabs.setCurrentWidget(dialog.details_tab)
        dialog.details_tab.ensureWidgetVisible(combo)
        combo.setFocus()
        self.app.processEvents()
        self.assertTrue(combo.hasFocus())
        self.assertGreaterEqual(label.width(), label.fontMetrics().horizontalAdvance(label.text()))
        style = QStyleOptionComboBox()
        combo.initStyleOption(style)
        edit_field = combo.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox, style, QStyle.SubControl.SC_ComboBoxEditField, combo,
        )
        QTest.keyClick(combo, Qt.Key.Key_Home)
        for index, (name, minimum) in enumerate((("待機なし", 0), ("0.5秒", 500), ("1秒", 1000),
                                                 ("2秒", 2000), ("3秒", 3000))):
            with self.subTest(minimum=minimum):
                self.assertEqual(combo.currentIndex(), index)
                self.assertEqual(combo.currentText(), name)
                self.assertEqual(dialog.get_settings()["ai_move_min_ms"], minimum)
                self.assertGreaterEqual(edit_field.width(), combo.fontMetrics().horizontalAdvance(name))
            if index + 1 < combo.count():
                QTest.keyClick(combo, Qt.Key.Key_Down)


class AiMoveSettingsGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.preferences = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.open_window()
        self.use_engine("normal")

    def open_window(self):
        self.window = MainWindow(kifu_settings=self.preferences)
        self.addCleanup(destroy_main_window, self.window)
        self.window.show()
        self.dialog = self.window.match_setting_dialog
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.addCleanup(self.close_window, self.window)

    def use_engine(self, mode):
        factory = patch("source.controller.game_controller.AIWorker", partial(
            AIWorker, arguments=("-u", str(FIXTURE), mode), timeouts=EngineTimeouts(stop_ms=250, quit_ms=250),
        ))
        factory.start()
        self.addCleanup(factory.stop)

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=6), "Qt処理の完了待ちが時間切れ")

    def close_window(self, window):
        game = window.controller
        engines = tuple(game._engines.values())
        window.close()
        self.wait(lambda: not window.isVisible() and not game._engines and not window.file_actions.saves.busy)
        for engine in engines:
            self.assertFalse(engine.is_busy)
            self.assertIsNone(engine._worker)
        timer = game._ai_move_timer
        if timer is not None:
            self.assertFalse(timer.isActive())
        self.wait(lambda: not any(t.name.startswith(("ki2-save", "ki2-replay")) for t in threads()))
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def run_dialog(self, edit, *, accept=True):
        errors = []
        dialog = self.dialog

        def interact():
            try:
                edit(dialog)
                if accept:
                    dialog._start_button.click()
                    self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
                else:
                    dialog.reject()
            except BaseException as exc:
                errors.append(exc)
                dialog.reject()

        QTimer.singleShot(0, interact)
        self.window.match_action.trigger()
        if errors:
            raise errors[0]

    @staticmethod
    def use_players(dialog, *, white_ai=False):
        dialog.black_engine_radio.setChecked(True)
        dialog.black_engine_combo.setCurrentText(PYTHON)
        if white_ai:
            dialog.white_engine_radio.setChecked(True)
            dialog.white_engine_combo.setCurrentText(PYTHON)
        else:
            dialog.white_human_radio.setChecked(True)

    def use_manual_timer(self):
        self.now = perf_counter()
        self.timer = ManualTimer()
        self.match._now = lambda: self.now
        self.match._schedule_ai_move = self.timer.arm

    def reflect(self):
        self.now = self.match._pending_ai_move.due_at
        self.timer.active()

    def test_first_gui_start_applies_one_second_and_uses_consistent_clock_sources(self):
        samples = []

        def now():
            samples.append(perf_counter())
            return samples[-1]

        with (patch("source.controller.match_clock.time", SimpleNamespace(monotonic=lambda: -1000.0,
                                                                          perf_counter=perf_counter)),
              patch.object(self.match, "_now", now)):
            self.run_dialog(self.use_players)
            self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
            clock = self.match.match_clock
            self.assertEqual(self.match._ai_move_min_ms, 1000)
            self.assertEqual(load_ai_move_min_ms(self.preferences), 1000)
            self.assertIn("着手を反映するまで待機中", self.window.status_label.text())
            self.assertIn("先手", self.window.status_label.text())
            start = samples[0]
            self.assertGreaterEqual(clock.turn_started_at, start)
            due = self.match._pending_ai_move.due_at
            self.assertAlmostEqual(due - start, 1.0)
            frozen = clock.elapsed_ms()
            before = clock.snapshot_remaining()
            self.assertGreaterEqual(frozen, 0)
            self.assertLess(frozen, 1000)
            self.assertIs(clock._turn_now, self.match._now)
            if perf_counter() < due - .05:
                run_events_for(20)
                self.assertEqual(clock.elapsed_ms(), frozen)
                self.assertEqual(clock.snapshot_remaining(), before)
            self.wait(lambda: len(self.match.position.move_history) == 1)
            self.assertGreaterEqual(perf_counter(), due)
            self.assertEqual(clock.remaining_ms["black"], before["black"] - frozen)
            self.assertIs(self.match.state, GameState.WAIT_HUMAN)
            self.assertGreaterEqual(clock.turn_started_at, due)
            self.assertLessEqual(clock.turn_started_at, perf_counter())
            self.assertIsNone(clock._turn_now)
            self.assertTrue(self.game.submit_human_move(Move(None, "6a", drop_piece="K")))
            self.assertIs(self.match.state, GameState.WAIT_AI)
            self.assertIn("AIの手番", self.window.status_label.text())
            self.assertIs(clock._turn_now, self.match._now)
            self.assertGreaterEqual(clock.turn_started_at, due)

    def test_gui_zero_is_immediate_and_restored_in_fresh_window(self):
        def choose_no_wait(dialog):
            self.use_players(dialog)
            dialog.load_ai_move_min_ms(0)

        self.run_dialog(choose_no_wait)
        self.wait(lambda: self.match.state == GameState.WAIT_HUMAN)
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
        self.assertIsNone(self.game._ai_move_timer)
        self.preferences.sync()
        path = self.preferences.fileName()
        self.close_window(self.window)
        self.preferences = QSettings(path, QSettings.Format.IniFormat)
        self.open_window()

        def restored(dialog):
            self.assertEqual(dialog.ai_move_min_combo.currentData(), 0)
            self.use_players(dialog)

        self.run_dialog(restored)
        self.wait(lambda: self.match.state == GameState.WAIT_HUMAN)
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
        self.assertEqual(self.match._ai_move_min_ms, 0)
        self.assertIsNone(self.game._ai_move_timer)

    def test_human_only_disables_control_and_does_not_erase_preference(self):
        store_ai_move_min_ms(self.preferences, 3000)

        def humans(dialog):
            dialog.black_human_radio.setChecked(True)
            dialog.white_human_radio.setChecked(True)
            self.assertFalse(dialog.ai_move_min_combo.isEnabled())
            self.assertEqual(dialog.ai_move_min_combo.currentData(), 3000)
            dialog.white_engine_radio.setChecked(True)
            self.assertTrue(dialog.ai_move_min_combo.isEnabled())
            self.assertEqual(dialog.ai_move_min_combo.currentData(), 3000)
            dialog.white_human_radio.setChecked(True)

        self.run_dialog(humans)
        self.assertEqual(load_ai_move_min_ms(self.preferences), 3000)
        self.assertTrue(self.game.submit_human_move(FIRST_MOVE))
        self.assertIs(self.match.state, GameState.WAIT_HUMAN)
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
        self.assertIsNone(self.game._ai_move_timer)

    def test_cancelling_first_dialog_does_not_create_preference(self):
        self.run_dialog(lambda dialog: dialog.load_ai_move_min_ms(2000), accept=False)
        self.assertFalse(self.preferences.contains(AI_MOVE_MIN_MS_KEY))
        self.assertTrue(self.match.is_unstarted)

    def test_cancel_keeps_old_setting_and_accepting_new_match_drops_old_timer(self):
        self.use_manual_timer()
        store_ai_move_min_ms(self.preferences, 500)
        self.run_dialog(self.use_players)
        self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
        match_id = self.match.match_id
        original, old_notify = self.match._pending_ai_move, self.timer.active
        self.run_dialog(lambda dialog: dialog.load_ai_move_min_ms(2000), accept=False)
        self.assertEqual(load_ai_move_min_ms(self.preferences), 500)
        self.assertEqual(self.match.match_id, match_id)
        self.assertEqual(self.match._ai_move_min_ms, 500)
        self.assertIs(self.match._pending_ai_move, original)
        self.assertIs(self.timer.active, old_notify)

        def choose(dialog):
            self.assertEqual(dialog.ai_move_min_combo.currentData(), 500)
            dialog.load_ai_move_min_ms(2000)
            self.assertIs(self.match._pending_ai_move, original)
            self.assertEqual(self.match._ai_move_min_ms, 500)

        self.run_dialog(choose)
        self.wait(lambda: self.match.match_id != match_id and self.timer.active is not None)
        self.assertEqual(load_ai_move_min_ms(self.preferences), 2000)
        self.assertEqual(self.match._ai_move_min_ms, 2000)
        active = self.timer.active
        old_notify()
        self.assertIs(self.timer.active, active)
        self.assertFalse(self.match.position.move_history)
        self.reflect()
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])

    def test_ai_vs_ai_uses_same_gui_minimum_for_placement_and_battle(self):
        self.use_engine("repetition")
        self.use_manual_timer()

        def choose(dialog):
            self.use_players(dialog, white_ai=True)
            dialog.load_ai_move_min_ms(500)

        self.run_dialog(choose)
        for ply in range(13):
            self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
            self.assertEqual(self.match.position.phase, "配置" if ply < 12 else "対局")
            self.assertEqual(len(self.match.position.move_history), ply)
            self.assertEqual(self.timer.calls[-1][0], 500)
            self.reflect()
        self.assertEqual(len(self.match.position.move_history), 13)
        self.assertEqual(self.game.capture_game_record().record.plies, 1)

    def test_gui_setting_survives_confirmed_rematch_and_automatic_side_swap(self):
        self.use_engine("repetition")
        self.use_manual_timer()
        for method, automatic in ((Adjudication.RESTART, False), (Adjudication.SWAP, True)):
            with self.subTest(method=method, automatic=automatic):
                def choose(dialog):
                    self.use_players(dialog, white_ai=True)
                    dialog.black_name_edit.setText("first")
                    dialog.white_name_edit.setText("second")
                    dialog.load_ai_move_min_ms(3000)
                    dialog.repetition_adjudication_combo.setCurrentIndex(
                        dialog.repetition_adjudication_combo.findData(method),
                    )
                    dialog.restart_mode_combo.setCurrentIndex(int(automatic))

                self.run_dialog(choose)
                self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
                match_id = self.match.match_id
                with patch.object(self.game, "_confirm_rematch", return_value=True) as confirm:
                    for _ in range(28):
                        self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
                        self.reflect()
                    self.wait(lambda: self.match.match_id != match_id and self.match.state == GameState.WAIT_AI_MOVE)
                self.assertEqual(confirm.call_count, int(not automatic))
                self.assertEqual(self.timer.calls[-1][0], 3000)
                self.assertEqual(self.game._match_settings["black_name"], "second" if automatic else "first")
                self.assertEqual(load_ai_move_min_ms(self.preferences), 3000)
                self.game.interrupt_match()
                self.wait(lambda: not self.game._engines)
