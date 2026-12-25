import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox

from experimental_wdl_support import mock_experimental_manifest
from qt_test_support import destroy_widgets, wait_for_qt
from test_analysis_gui import analysis_palette
from test_experimental_wdl import reference_manifest
from source.controller.end_settings import EndSettings
from source.engine.search_limits import SearchMode, SearchSettings
from source.gui.match_setting_dialog import MatchSettingDialog


class MatchSettingsTabsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(self.app.setPalette, QPalette(self.app.palette()))
        self.app.setPalette(analysis_palette(os.environ.get("ROKU_ANALYSIS_TEST_THEME") == "dark"))
        self.dialog = MatchSettingDialog()
        self.addCleanup(destroy_widgets, self.dialog)
        self.addCleanup(self.dialog.close)
        self.dialog.show()
        self.app.processEvents()
        self.tabs = self.dialog.tabs
        self.basic, self.details, self.wdl = (self.tabs.widget(index) for index in range(3))
        self.buttons = self.dialog.findChild(QDialogButtonBox)

    def show_tab(self, page):
        self.tabs.setCurrentWidget(page)
        self.app.processEvents()

    def set_time(self, mode):
        combo = self.dialog.time_settings.mode_combo
        combo.setCurrentIndex(combo.findData(mode))

    def use_search(self, row, mode, value=None):
        _, combo, inputs = self.dialog._search_rows[row]
        combo.setCurrentIndex(combo.findData(mode))
        if value is not None:
            inputs[mode].setText(str(value))
        return combo, inputs

    def assert_focus(self, field):
        focus = self.dialog.focusWidget()
        self.assertTrue(focus is field or field.isAncestorOf(focus), (field, focus))

    def test_tabs_and_fixed_start_cancel_buttons_fit_both_window_sizes(self):
        self.assertEqual([self.tabs.tabText(index) for index in range(3)], ["基本", "詳細", "試験的WDL"])
        self.assertIs(self.tabs.currentWidget(), self.basic)
        self.assertFalse(self.tabs.isAncestorOf(self.buttons))
        for width, height in ((1100, 620), (640, 420)):
            self.dialog.resize(width, height)
            self.assertEqual((self.dialog.width(), self.dialog.height()), (width, height))
            for tab, target in ((self.basic, self.dialog.start_position_details_button),
                                (self.details, self.dialog.swap_side_each_game_check),
                                (self.wdl, self.dialog.experimental_wdl_check)):
                with self.subTest(size=(width, height), tab=self.tabs.indexOf(tab)):
                    self.show_tab(tab)
                    self.assertEqual(tab.horizontalScrollBar().maximum(), 0)
                    tab.ensureWidgetVisible(target)
                    self.assertTrue(tab.viewport().rect().contains(
                        target.mapTo(tab.viewport(), target.rect().center())
                    ))
                    for button in self.buttons.buttons():
                        self.assertTrue(button.isVisible() and button.isEnabled())
                        self.assertTrue(self.dialog.rect().contains(button.mapTo(self.dialog, button.rect().center())))
        self.show_tab(self.basic)
        self.dialog.start_position_details_button.click()
        self.assertIs(self.tabs.currentWidget(), self.details)
        self.assert_focus(self.dialog.start_initial_radio)
        self.dialog.begin_edit()
        self.assertIs(self.tabs.currentWidget(), self.basic)
        self.assertEqual(self.basic.verticalScrollBar().value(), 0)

    def test_tab_key_order_follows_players_and_end_fields(self):
        dialog = self.dialog
        dialog.black_engine_radio.setFocus()
        for field in (dialog.black_name_edit, dialog.black_engine_combo, dialog.black_engine_button,
                      dialog.white_engine_radio, dialog.white_name_edit):
            QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Tab)
            self.assert_focus(field)
        self.tabs.tabBar().setFocus()
        QTest.keyClick(self.tabs.tabBar(), Qt.Key.Key_Right)
        self.assertIs(self.tabs.currentWidget(), self.details)
        dialog.mutual_entry_check.setChecked(True)
        dialog.repetition_adjudication_combo.setFocus()
        for field in (dialog.mutual_entry_check, dialog.mutual_entry_plies_edit,
                      dialog.mutual_entry_adjudication_combo, dialog.impasse_scoring_check):
            QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Tab)
            self.assert_focus(field)

    def test_player_changes_hide_only_unused_engine_and_search_rows(self):
        dialog = self.dialog
        dialog.resize(640, 420)
        dialog.black_engine_combo.addItem("C:/" + "engine_folder/" * 18 + "engine.exe")
        dialog.black_engine_combo.setCurrentIndex(1)
        selected = dialog.black_engine_combo.currentText()
        self.use_search("common", SearchMode.NODES, 45123)
        self.use_search("white", SearchMode.MOVETIME, 311)
        self.assertTrue(dialog.search_common_check.isVisible())
        self.assertTrue(dialog.black_engine_button.isVisible())
        self.assertTrue(dialog.white_engine_button.isVisible())
        self.assertEqual(dialog.get_settings()["black_search_settings"].value, 45123)
        self.app.processEvents()
        self.assertEqual(self.basic.horizontalScrollBar().maximum(), 0)

        dialog.black_human_radio.setChecked(True)
        self.assertTrue(dialog.black_name_edit.isVisible())
        self.assertFalse(dialog.black_engine_combo.isVisible())
        self.assertFalse(dialog.black_engine_button.isVisible())
        self.assertTrue(dialog.white_engine_button.isVisible())
        self.assertFalse(dialog.search_common_check.isVisible())
        self.assertEqual(dialog.get_settings()["white_search_settings"], SearchSettings(SearchMode.MOVETIME, 311))
        self.assertNotIn("black_search_settings", dialog.get_settings())
        self.assertEqual(dialog.get_settings()["black_engine_path"], "")
        self.assertFalse(dialog._search_rows["black"][1].isVisible())

        dialog.white_human_radio.setChecked(True)
        self.assertFalse(dialog.white_engine_button.isVisible())
        self.assertFalse(dialog.search_group.isVisible())
        self.assertNotIn("white_search_settings", dialog.get_settings())
        dialog.black_engine_radio.setChecked(True)
        dialog.white_engine_radio.setChecked(True)
        self.assertEqual(dialog.black_engine_combo.currentText(), selected)
        self.assertEqual(dialog.get_settings()["black_engine_path"], selected)
        self.assertEqual(dialog.get_settings()["white_search_settings"].value, 45123)

    def test_search_methods_show_only_their_fields_and_retain_hidden_values(self):
        dialog = self.dialog
        dialog.search_common_check.setChecked(False)
        for mode, value in ((SearchMode.DEPTH, 5), (SearchMode.NODES, 99000), (SearchMode.MOVETIME, 325)):
            self.use_search("black", mode, value)
        _, inputs = self.use_search("black", SearchMode.CLOCK)
        for mode, value in ((SearchMode.CLOCK, None), (SearchMode.MOVETIME, 325),
                            (SearchMode.NODES, 99000), (SearchMode.DEPTH, 5)):
            with self.subTest(mode=mode):
                self.use_search("black", mode)
                self.assertEqual({key for key, field in inputs.items() if field.isVisible()},
                                 {mode} if value is not None else set())
                self.assertEqual(dialog.search_monitor_edit.isVisible(), mode in (SearchMode.NODES, SearchMode.DEPTH))
                self.assertEqual(dialog.get_settings()["black_search_settings"].value, value)
        inputs[SearchMode.NODES].setText("bad inactive value")
        self.assertEqual(dialog.get_settings()["black_search_settings"].value, 5)

    def test_basic_and_details_errors_switch_tabs_and_focus_without_resetting_draft(self):
        dialog = self.dialog
        dialog.black_name_edit.setText("先手の下書き")
        combo, fields = self.use_search("common", SearchMode.DEPTH, "invalid")
        dialog.mutual_entry_check.setChecked(True)
        dialog.mutual_entry_plies_edit.setText("10001")
        self.show_tab(self.wdl)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertIs(self.tabs.currentWidget(), self.details)
        self.assert_focus(dialog.mutual_entry_plies_edit)
        self.assertIn("1〜10000", dialog.end_error_label.text())
        self.assertEqual(dialog.mutual_entry_plies_edit.text(), "10001")
        self.assertEqual(fields[SearchMode.DEPTH].text(), "invalid")

        dialog.mutual_entry_plies_edit.setText("21")
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertIs(self.tabs.currentWidget(), self.basic)
        self.assert_focus(fields[SearchMode.DEPTH])
        self.assertIn("探索深さ", dialog.search_error_label.text())
        self.use_search("common", SearchMode.CLOCK)
        self.set_time("none")
        self.show_tab(self.details)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertIs(self.tabs.currentWidget(), self.basic)
        self.assert_focus(combo)
        self.assertIn("時間制限なし", dialog.search_error_label.text())
        self.assertEqual(dialog.black_name_edit.text(), "先手の下書き")
        self.assertEqual(dialog.mutual_entry_plies_edit.text(), "21")

    def test_autosave_error_routes_to_details_then_valid_directory_accepts(self):
        dialog = self.dialog
        root = self.enterContext(TemporaryDirectory(prefix="roku-settings-tabs-"))
        dialog.auto_save_check.setChecked(True)
        dialog.save_dir_edit.setText("relative")
        self.show_tab(self.basic)
        with patch("source.gui.match_setting_dialog.KifuDialogs.confirm", return_value=False) as confirm:
            self.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        confirm.assert_called_once()
        self.assertIs(self.tabs.currentWidget(), self.details)
        self.assert_focus(dialog.save_dir_edit)
        self.assertIn("絶対パス", dialog.autosave_error_label.text())
        self.assertEqual(dialog.save_dir_edit.text(), "relative")
        dialog.save_dir_edit.setText(root)
        self.show_tab(self.wdl)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertTrue(wait_for_qt(lambda: dialog.result() == QDialog.DialogCode.Accepted, seconds=3))
        self.assertEqual(dialog.get_settings()["autosave"].directory, Path(root))

    def test_c0001_preview_and_wdl_checks_keep_ordinary_draft_and_consent_separate(self):
        dialog = self.dialog
        root = Path(self.enterContext(TemporaryDirectory(prefix="roku-settings-wdl-")))
        path, _, _ = mock_experimental_manifest(root, end=EndSettings.from_mapping(dialog.get_settings()))
        manifest = reference_manifest(path)
        self.set_time("none")
        self.use_search("common", SearchMode.DEPTH, 7)
        with patch("source.gui.match_setting_dialog.load_experimental_manifest", return_value=manifest):
            dialog.set_experimental_manifest(path)
        self.show_tab(self.wdl)
        self.assertFalse(dialog.experimental_wdl_plan.isVisible())
        dialog.experimental_preset_check.setChecked(True)
        self.assertFalse(dialog.experimental_wdl_check.isChecked())
        self.assertIs(dialog.experimental_manifest, manifest)
        self.assertIn("照合後に適用予定", dialog.experimental_wdl_plan.text())
        self.assertIn("12,000", dialog.experimental_wdl_plan.text())
        self.assertIn("50,000", dialog.experimental_wdl_plan.text())
        self.assertIn("対局準備時", dialog.experimental_wdl_note.text())
        self.assertEqual(dialog.get_settings()["black_search_settings"].value, 7)

        self.show_tab(self.details)
        dialog.start_file_radio.setChecked(True)
        dialog.position_file_edit.setText("opening.sfen")
        dialog.swap_side_each_position_check.setChecked(True)
        dialog.continuous_check.setChecked(True)
        dialog.max_moves_check.setChecked(True)
        self.assertIn("進行に未接続", dialog.start_position_summary.text())
        settings = dialog.get_settings()
        self.assertEqual(settings["start_position_mode"], "position_file")
        self.assertEqual(settings["position_file_path"], "opening.sfen")
        self.assertTrue(settings["swap_side_each_position"] and settings["continuous_enabled"] and settings["max_moves_enabled"])
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertIs(self.tabs.currentWidget(), self.wdl)
        self.assertIn("標準局面", dialog.experimental_wdl_note.text())
        dialog.start_initial_radio.setChecked(True)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertIn("連続対局", dialog.experimental_wdl_note.text())
        self.assertTrue(dialog.continuous_check.isChecked())
        dialog.reset_experimental_wdl()
        self.assertFalse(dialog.experimental_preset_check.isChecked())
        self.assertFalse(dialog.experimental_wdl_check.isChecked())

    def test_bad_manifest_consent_routes_to_wdl_with_load_reason(self):
        dialog = self.dialog
        path = Path(self.enterContext(TemporaryDirectory(prefix="roku-invalid-manifest-"))) / "manifest.json"
        path.write_text("{}", encoding="utf-8")
        dialog.set_experimental_manifest(path)
        dialog.experimental_wdl_check.setChecked(True)
        self.show_tab(self.basic)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertIs(self.tabs.currentWidget(), self.wdl)
        self.assert_focus(dialog.experimental_manifest_button)
        self.assertIn("試験用マニフェストを確認できません", dialog.experimental_wdl_note.text())
        self.assertTrue(dialog.experimental_wdl_check.isChecked())
