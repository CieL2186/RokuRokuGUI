import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, current_thread, enumerate as list_threads
import unittest
from unittest.mock import patch

from PySide6.QtCore import QRect, QSettings, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from qt_test_support import destroy_widgets, wait_for_qt
from source.controller.match_controller import GameState
from source.core.move import Move
from source.debug_log import LogContext, LogKind, LogSeat
from source.debug_log_export import ExportFormat, ExportScope, ExportSelection, save_debug_log
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.gui.debug_log_output import DebugLogExportDialog, DebugLogSettingsDialog, export_file_dialog
from source.gui.debug_log_preferences import fit_geometry, load_preferences
from source.gui.debug_window import DebugWindow
from source.gui.kifu_dialogs import SaveChoice
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat
from test_ai_move_pacing import ManualTimer
from test_debug_log_view import choose, scope
from test_engine_communication import FIXTURE, PYTHON
from test_impasse import contested_position


ALL = ExportSelection(ExportScope.ALL)


class TestWithQt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.settings = QSettings(str(self.root / "prefs.ini"), QSettings.Format.IniFormat)
        self.addCleanup(self.settings.sync)

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=7), "Qtの処理待ちが時間切れ")


class DebugLogPreferencesGuiTest(TestWithQt):
    def standalone(self):
        window = DebugWindow(settings=self.settings)
        self.addCleanup(destroy_widgets, window)
        self.addCleanup(window.close)
        self.addCleanup(window.shutdown)
        window.show()
        self.app.processEvents()
        return window

    def test_invalid_qsettings_defaults_and_geometry_on_changed_monitor(self):
        invalid = {"mode": "unexpected", "geometry": "(1,2)", "verticalSplit": 0, "horizontalSplit": 1300,
                   "sync": 0, "follow": "off", "recording": [False], "wrap": 1, "details": {},
                   "retainedRows": True, "lastSaveDirectory": "relative/path"}
        for key, value in invalid.items():
            self.settings.setValue(f"debugLog/{key}", value)
        actual = load_preferences(self.settings)
        self.assertEqual((actual.mode, actual.geometry, actual.vertical_split, actual.horizontal_split),
                         ("vertical", None, 500, 500))
        self.assertEqual((actual.sync, actual.follow, actual.recording, actual.wrap, actual.details),
                         (True, True, True, False, False))
        self.assertEqual((actual.retained_rows, actual.last_directory), (10_000, ""))
        screens = [QRect(0, 0, 1920, 1040), QRect(-1280, 0, 1280, 980)]
        moved = fit_geometry(QRect(-1600, 100, 1000, 900), screens)
        self.assertTrue(screens[1].contains(moved))
        single = fit_geometry(QRect(-1800, 1500, 2500, 1600), screens[:1])
        self.assertEqual(single, screens[0])

    def test_saved_view_flags_geometry_and_each_split_restore_in_separate_process(self):
        self.settings.setValue("other/sample", "keep")
        window = self.standalone()
        window.resize(950, 615)
        window.move(35, 45)
        self.app.processEvents()
        window.splitter.moveSplitter(window.splitter.sizes()[0] + 80, 1)
        vertical = load_preferences(self.settings).vertical_split
        self.assertGreater(vertical, 500)
        choose(window.mode_combo, "horizontal")
        window.splitter.moveSplitter(window.splitter.sizes()[0] - 100, 1)
        horizontal = load_preferences(self.settings).horizontal_split
        self.assertLess(horizontal, 500)
        choose(window.mode_combo, "vertical")
        first, second = window.splitter.sizes()
        self.assertAlmostEqual(first / (first + second), vertical / 1000, delta=0.04)
        choose(window.mode_combo, "horizontal")
        window.sync.setChecked(False)
        window.follow.setChecked(False)
        window.recording.setChecked(False)
        window.wrap.setChecked(True)
        window.details.setChecked(True)
        window._set_retained_rows(5_000)
        window.close()
        self.settings.sync()
        self.assertIsNotNone(load_preferences(self.settings).geometry)
        script = """
import json, sys
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from source.gui.debug_window import DebugWindow
from source.gui.debug_log_preferences import load_preferences
app = QApplication([])
s = QSettings(sys.argv[1], QSettings.Format.IniFormat)
p = load_preferences(s)
w = DebugWindow(settings=s)
w.show()
app.processEvents()
print(json.dumps([w.mode_combo.currentData(), w.sync.isChecked(), w.follow.isChecked(), w.recording.isChecked(),
                  w.wrap.isChecked(), w.details.isChecked(), w.journal.limits.retained_rows,
                  p.vertical_split, p.horizontal_split, s.value('other/sample'), w.inbox.stats()[0],
                  w._drain_timer.isActive(), w.round_spin.value(), w.match_combo.currentData(),
                  w.geometry().width() > 0]))
w.shutdown()
w.close()
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, self.settings.fileName()], text=True,
                                capture_output=True, timeout=15, check=True,
                                env=os.environ | {"QT_QPA_PLATFORM": "offscreen"})
        self.assertEqual(json.loads(result.stdout),
                         ["horizontal", False, False, False, True, True, 5_000, vertical, horizontal, "keep",
                          0, False, 1, None, True])

    def test_settings_accept_cancel_and_shrink_with_no_resurrection(self):
        window = self.standalone()
        black = scope(LogSeat.BLACK)
        for start in range(0, 610, 30):
            for number in range(start, min(start + 30, 610)):
                window.inbox.post(LogKind.INFO, f"raw {number}", black)
            window._drain()
        self.assertEqual(window.journal.size[0], 610)
        QTest.mouseClick(window.settings_button, Qt.MouseButton.LeftButton)
        self.assertIsInstance(window._dialog, DebugLogSettingsDialog)
        self.assertEqual([window._dialog.rows_combo.itemData(i) for i in range(4)], [1_000, 5_000, 10_000, 50_000])
        choose(window._dialog.rows_combo, 1_000)
        window._dialog.reject()
        self.assertEqual(window.journal.limits.retained_rows, 10_000)
        self.assertEqual(window.journal.size[0], 610)
        self.assertIsNone(self.settings.value("debugLog/retainedRows"))
        window.settings_button.click()
        choose(window._dialog.rows_combo, 1_000)
        window._dialog.accept()
        rows = tuple(window.journal.entries())
        self.assertLess(len(rows), 610)
        self.assertIn("削除", window.output_status.text())
        self.assertEqual(load_preferences(self.settings).retained_rows, 1_000)
        window.settings_button.click()
        choose(window._dialog.rows_combo, 50_000)
        window._dialog.accept()
        self.assertEqual(tuple(window.journal.entries()), rows)
        self.assertEqual(load_preferences(self.settings).retained_rows, 50_000)
        window.close()
        self.settings.setValue("debugLog/follow", False)
        self.settings.setValue("debugLog/mode", "chronological")
        restored = DebugWindow(settings=self.settings)
        self.addCleanup(destroy_widgets, restored)
        self.addCleanup(restored.close)
        self.addCleanup(restored.shutdown)
        restored.append_log("最初に開く前のログ")
        restored._drain()
        restored.show()
        self.assertIn("最初に開く前のログ", restored.log_edit.toPlainText())
        restored.append_log("自動追従を止めた後のログ")
        restored._drain()
        restored._render()
        self.assertNotIn("自動追従を止めた後のログ", restored.log_edit.toPlainText())

    def test_both_dialogs_follow_light_and_dark_palettes(self):
        self.addCleanup(self.app.setPalette, self.app.palette())
        window = self.standalone()
        for bg, fg in (("#ffffff", "#111111"), ("#242532", "#eeeeef")):
            palette = QPalette()
            palette.setColor(QPalette.ColorRole.Window, QColor(bg))
            palette.setColor(QPalette.ColorRole.WindowText, QColor(fg))
            self.app.setPalette(palette)
            for button, dialog_type in ((window.settings_button, DebugLogSettingsDialog),
                                        (window.save_button, DebugLogExportDialog)):
                button.click()
                dialog = window._dialog
                self.assertIsInstance(dialog, dialog_type)
                self.assertEqual(dialog.palette().color(QPalette.ColorRole.Window), QColor(bg))
                self.assertEqual(dialog.palette().color(QPalette.ColorRole.WindowText), QColor(fg))
                self.assertTrue(dialog.buttons.isVisible())
                self.assertFalse(dialog.styleSheet())
                dialog.reject()


class DebugLogOutputGuiTest(TestWithQt):
    def setUp(self):
        super().setUp()
        self.window = DebugWindow(settings=self.settings)
        self.addCleanup(destroy_widgets, self.window)
        self.addCleanup(self.window.close)
        self.addCleanup(self.window.shutdown)
        self.window.show()
        self.black = scope(LogSeat.BLACK)
        self.white = scope(LogSeat.WHITE)
        for context, message in ((self.black, "先手の <検索>"), (self.white, "後手の探索")):
            self.window.inbox.post(LogKind.SEARCH, message, context)
            self.window.inbox.post(LogKind.COMMITTED, "3e3d", context)
        self.window.inbox.post(LogKind.SYSTEM, "開始", LogContext(series_id=2, match_id=5))
        self.window._drain()
        self.window._render()

    def test_synchronized_search_candidates_and_file_picker_produce_utf8(self):
        window = self.window
        window.jump.click()
        window.save_button.click()
        dialog = window._dialog
        options = [dialog.scope_combo.itemData(i) for i in range(dialog.scope_combo.count())]
        choices = [option for option in options if option is not None and option.scope is ExportScope.SEARCH]
        self.assertEqual({option.search for option in choices}, {self.black.search_key, self.white.search_key})
        self.assertTrue(any(option and option.match == (2, 5) for option in options))
        target = choices[1]
        choose(dialog.scope_combo, target)
        choose(dialog.format_combo, ExportFormat.JSON_LINES)
        path = self.root / "手動ログ.jsonl"

        def use_widget(parent, output_format, directory):
            picker = export_file_dialog(parent, output_format, directory)
            picker.setOption(QFileDialog.Option.DontUseNativeDialog)
            picker.setDirectory(str(self.root))
            return picker

        with patch("source.gui.debug_window.export_file_dialog", side_effect=use_widget):
            dialog.accept()
        picker = window._dialog
        self.assertIsInstance(picker, QFileDialog)
        picker.selectFile(str(path))
        picker.accept()
        self.wait(lambda: not window.export_busy and path.is_file())
        metadata, *entries = map(json.loads, path.read_text(encoding="utf-8").splitlines())
        self.assertEqual(metadata["selection"]["search_id"], target.search[-1])
        self.assertTrue(all(entry["context"]["seat"] == target.search[2].value for entry in entries))
        self.assertEqual(load_preferences(self.settings).last_directory, str(self.root))

    def test_off_recording_snapshot_survives_clear_and_later_logs_without_queueing_second_request(self):
        window = self.window
        path = self.root / "frozen.txt"
        entered, release = Event(), Event()

        def slow(*args):
            entered.set()
            release.wait(7)
            return save_debug_log(*args)

        with patch("source.gui.debug_log_output.save_debug_log", side_effect=slow):
            window.set_recording(False)
            self.assertTrue(window._start_export(path, ExportFormat.TEXT, ALL))
            try:
                self.wait(entered.is_set)
                self.assertFalse(window._start_export(self.root / "extra.txt", ExportFormat.TEXT, ALL))
                window.clear()
                window.set_recording(True)
                window.append_log("消去後に生成したログ")
                window._drain()
            finally:
                release.set()
            self.wait(lambda: not window.export_busy)
        text = path.read_text(encoding="utf-8")
        self.assertIn("先手の <検索>", text)
        self.assertNotIn("消去後に生成", text)
        self.assertFalse((self.root / "extra.txt").exists())

    def test_overwrite_cancel_then_accept_through_confirmation(self):
        window = self.window
        path = self.root / "existing.txt"
        path.write_bytes(b"keep")
        self.assertTrue(window._start_export(path, ExportFormat.TEXT, ALL))
        self.wait(lambda: window._dialog is not None)
        window._dialog.reject()
        self.wait(lambda: not window.export_busy)
        self.assertEqual(path.read_bytes(), b"keep")
        self.assertEqual(load_preferences(self.settings).last_directory, "")
        self.assertTrue(window._start_export(path, ExportFormat.TEXT, ALL))
        self.wait(lambda: window._dialog is not None)
        QTest.mouseClick(window._dialog.overwrite_button, Qt.MouseButton.LeftButton)
        self.wait(lambda: not window.export_busy)
        self.assertIn("保存日時", path.read_text(encoding="utf-8"))
        self.assertEqual(load_preferences(self.settings).last_directory, str(self.root))

    def test_worker_failure_keeps_successful_directory_and_dialog_usable(self):
        window = self.window
        self.settings.setValue("debugLog/lastSaveDirectory", str(self.root))
        path = self.root / "missing" / "failed.txt"
        self.assertTrue(window._start_export(path, ExportFormat.TEXT, ALL))
        self.wait(lambda: not window.export_busy)
        self.assertIn("一時ファイルを作成できません", window.output_status.text())
        self.assertEqual(load_preferences(self.settings).last_directory, str(self.root))
        self.assertTrue(window.save_button.isEnabled())
        self.assertFalse(path.exists() or list(self.root.rglob("*.tmp")))

    def test_debug_window_hide_continues_running_export(self):
        window = self.window
        destination = self.root / "background.txt"
        self.assertTrue(window._start_export(destination, ExportFormat.TEXT, ALL))
        window.close()
        self.wait(lambda: not window.export_busy)
        self.assertTrue(destination.is_file())
        self.assertFalse(window.isVisible() or window._save_worker._timer.isActive())
        window.show()
        self.assertIn("行保存しました", window.output_status.text())


class DebugLogCombinedGuiTest(TestWithQt):
    def setUp(self):
        super().setUp()
        self.window = MainWindow(kifu_settings=self.settings)
        self.window.show()
        self.debug = self.window.debug_window
        self.debug.show()
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.actions = self.window.file_actions
        self.addCleanup(self.close)

    def close(self):
        with patch.object(self.actions.dialogs, "choose_exit", return_value="wait"):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.game._engines and not self.actions.saves.busy)
        self.addCleanup(destroy_widgets, self.window, self.debug)
        self.assertFalse(self.debug.isVisible() or self.debug._drain_timer.isActive())
        self.wait(lambda: not any(thread.name.startswith(("debug-log-save", "ki2-save")) for thread in list_threads()))
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_log_and_kifu_save_overlap_during_ai_wait_without_clock_or_record_changes(self):
        manual = ManualTimer()
        now = 0.0
        self.match._now = lambda: now
        self.match._schedule_ai_move = manual.arm

        def worker(side, **kwargs):
            mode = "impasse_black" if side == "black" else "impasse_white"
            return AIWorker(side, **kwargs, arguments=("-u", str(FIXTURE), mode),
                            timeouts=EngineTimeouts(stop_ms=250, quit_ms=250))

        with patch("source.controller.game_controller.AIWorker", worker):
            self.game._request_new_game({"black_player": "AI", "white_player": "AI", "black_engine_path": PYTHON,
                                         "white_engine_path": PYTHON, "ai_move_min_ms": 1000, "show_game_result": False,
                                         "time_mode": "main_time", "main_time_min": 1,
                                         "autosave": AutosaveSettings(True, self.root, interrupted=True)}, contested_position())
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE and self.debug.journal.size[0] > 0)
        waited, release = Event(), Event()
        pending_threads = []

        def slow(*args):
            pending_threads.append(current_thread().name)
            waited.set()
            release.wait(7)
            return save_debug_log(*args)

        with patch("source.gui.debug_log_output.save_debug_log", side_effect=slow):
            self.debug._start_export(self.root / "concurrent.jsonl", ExportFormat.JSON_LINES, ALL)
            try:
                self.wait(waited.is_set)
                now = self.match._pending_ai_move.due_at
                manual.active()
                self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
                self.assertEqual(self.game.match_clock.snapshot_remaining(), {"black": 60_000, "white": 60_000})
                path = self.root / "manual.ki2"
                choice = SaveChoice(str(path), Ki2OutputFormat.ENRICHED)
                with patch.object(self.actions.dialogs, "choose_save", return_value=choice):
                    self.window.save_kifu_action.trigger()
                self.wait(lambda: path.exists() and not self.actions.worker.busy)
                self.game.interrupt_match()
                self.wait(lambda: not self.game._engines and not self.actions.saves.busy)
                self.assertTrue(self.debug.export_busy)
            finally:
                release.set()
            self.wait(lambda: not self.debug.export_busy)
        self.assertEqual(len(list(self.root.glob("*.ki2"))), 2)
        for saved in self.root.glob("*.ki2"):
            self.assertEqual(load_ki2(saved).record.moves, (Move("6b", "5b"),))
        self.assertTrue(pending_threads[0].startswith("debug-log-save"))

    def test_main_close_cancels_inflight_export_while_leaving_existing_file(self):
        self.debug.append_log("保存試験")
        self.wait(lambda: self.debug.journal.size[0] > 0)
        target = self.root / "keep.txt"
        target.write_bytes(b"keep")
        entered, release = Event(), Event()

        def slow(*args):
            entered.set()
            release.wait(7)
            return save_debug_log(*args)

        with patch("source.gui.debug_log_output.save_debug_log", side_effect=slow):
            self.assertTrue(self.debug._start_export(target, ExportFormat.TEXT, ALL))
            self.wait(lambda: self.debug._dialog is not None)
            self.debug._dialog.overwrite_button.click()
            try:
                self.wait(entered.is_set)
                with patch.object(self.actions.dialogs, "choose_exit", return_value="wait"):
                    self.assertFalse(self.window.close())
                self.assertTrue(self.window.isVisible() and self.debug.export_busy)
                self.assertTrue(self.window._closing_window)
            finally:
                release.set()
            self.wait(lambda: not self.window.isVisible())
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertFalse(self.debug._save_worker._timer.isActive())

    def test_log_settings_and_save_while_result_visible_and_replay_active(self):
        self.game._request_new_game({}, contested_position())
        self.assertTrue(self.game.submit_human_move(Move("6b", "5b")))
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        self.wait(lambda: self.window._game_result_dialog is not None and self.window._game_result_dialog.isVisible())
        popup = self.window._game_result_dialog
        self.debug.settings_button.click()
        choose(self.debug._dialog.rows_combo, 1_000)
        self.debug._dialog.accept()
        self.assertIs(self.window._game_result_dialog, popup)
        self.assertTrue(self.window.request_current_replay())
        self.wait(lambda: self.window._replay is not None)
        identity = self.window._replay
        self.debug._start_export(self.root / "missing" / "replay.txt", ExportFormat.TEXT, ALL)
        self.wait(lambda: not self.debug.export_busy)
        self.assertIn("ログを保存できませんでした", self.debug.output_status.text())
        self.assertIs(self.window._replay, identity)
        self.debug._start_export(self.root / "replay.txt", ExportFormat.TEXT, ALL)
        self.wait(lambda: not self.debug.export_busy)
        self.assertTrue((self.root / "replay.txt").is_file())
        self.assertIs(self.window._replay, identity)
