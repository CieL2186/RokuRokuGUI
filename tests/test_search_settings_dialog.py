import os
import unittest

from PySide6.QtWidgets import QApplication, QDialog

from qt_test_support import destroy_widgets
from source.engine.search_limits import SEARCH_MODE_LABELS, SearchMode, SearchSettings
from source.gui.match_setting_dialog import MatchSettingDialog


class SearchSettingsDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.dialog = MatchSettingDialog()
        self.addCleanup(destroy_widgets, self.dialog)
        self.addCleanup(self.dialog.close)

    def row(self, side):
        _, combo, inputs = self.dialog._search_rows[side]
        return combo, inputs

    def set_mode(self, side, mode):
        combo, inputs = self.row(side)
        combo.setCurrentIndex(list(SEARCH_MODE_LABELS).index(mode))
        return inputs

    def test_active_fields_follow_players_common_setting_and_mode(self):
        dialog = self.dialog
        self.assertTrue(dialog.search_common_check.isEnabled())
        self.assertTrue(self.row("common")[0].isEnabled())
        self.assertFalse(self.row("black")[0].isEnabled())
        self.assertFalse(any(field.isEnabled() for field in self.row("common")[1].values()))
        inputs = self.set_mode("common", SearchMode.NODES)
        self.assertTrue(inputs[SearchMode.NODES].isEnabled())
        self.assertFalse(inputs[SearchMode.DEPTH].isEnabled())
        self.assertFalse(inputs[SearchMode.MOVETIME].isEnabled())
        self.assertTrue(dialog.search_monitor_edit.isEnabled())

        dialog.black_human_radio.setChecked(True)
        self.assertFalse(dialog.search_common_check.isEnabled())
        self.assertFalse(self.row("black")[0].isEnabled())
        self.assertTrue(self.row("white")[0].isEnabled())
        self.set_mode("white", SearchMode.MOVETIME)
        self.assertFalse(dialog.search_monitor_edit.isEnabled())
        dialog.white_human_radio.setChecked(True)
        self.assertFalse(dialog.search_group.isEnabled())

    def test_common_and_individual_edits_are_preserved_and_expanded(self):
        dialog = self.dialog
        mode = dialog.time_settings.mode_combo
        mode.setCurrentIndex(mode.findData("none"))
        common = self.set_mode("common", SearchMode.DEPTH)[SearchMode.DEPTH]
        common.setText("7")
        settings = dialog.get_settings()
        self.assertIs(settings["black_search_settings"], settings["white_search_settings"])
        self.assertEqual(settings["black_search_settings"], SearchSettings(SearchMode.DEPTH, 7, 3_600_000))
        dialog.search_common_check.setChecked(False)
        black = self.set_mode("black", SearchMode.NODES)[SearchMode.NODES]
        self.app.clipboard().setText("372000")
        black.selectAll()
        black.paste()
        white = self.set_mode("white", SearchMode.MOVETIME)[SearchMode.MOVETIME]
        white.setText("301")
        dialog.search_monitor_edit.setText("90")
        dialog.search_common_check.setChecked(True)
        self.assertEqual(common.text(), "7")
        dialog.search_common_check.setChecked(False)
        dialog.white_human_radio.setChecked(True)
        self.assertNotIn("white_search_settings", dialog.get_settings())
        dialog.white_engine_radio.setChecked(True)
        settings = dialog.get_settings()
        self.assertEqual(black.text(), "372000")
        self.assertEqual(white.text(), "301")
        self.assertEqual(settings["black_search_settings"], SearchSettings(SearchMode.NODES, 372_000, 5_400_000))
        self.assertEqual(settings["white_search_settings"], SearchSettings(SearchMode.MOVETIME, 301))

    def test_start_rejects_invalid_active_values_without_changing_the_text(self):
        dialog = self.dialog
        inputs = self.set_mode("common", SearchMode.MOVETIME)
        field = inputs[SearchMode.MOVETIME]
        for text in ("", "0", "-4", "1.5", "abc", "86400001"):
            with self.subTest(text=text):
                field.setText(text)
                dialog.accept()
                self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
                self.assertEqual(field.text(), text)
                self.assertIn("共通の固定思考時間（ms）", dialog.search_error_label.text())
                self.assertIn("1〜86400000", dialog.search_error_label.text())

        field.setText("300")
        inputs[SearchMode.DEPTH].setText("-1")
        dialog.search_monitor_edit.setText("不正")
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)

    def test_watchdog_range_is_only_checked_for_depth_and_nodes(self):
        dialog = self.dialog
        self.set_mode("common", SearchMode.NODES)
        for minutes in ("0", "1441"):
            with self.subTest(minutes=minutes):
                dialog.search_monitor_edit.setText(minutes)
                dialog.accept()
                self.assertIn("通信監視上限（分）", dialog.search_error_label.text())
                self.assertIn("1〜1440", dialog.search_error_label.text())
                self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        dialog.search_monitor_edit.setText("1440")
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.get_settings()["black_search_settings"].response_limit_ms, 86_400_000)

    def test_untimed_start_requires_fixed_settings_only_for_ai(self):
        dialog = self.dialog
        mode = dialog.time_settings.mode_combo
        mode.setCurrentIndex(mode.findData("none"))
        dialog.accept()
        self.assertIn("時間制限なし", dialog.search_error_label.text())
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        dialog.black_human_radio.setChecked(True)
        dialog.white_human_radio.setChecked(True)
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        settings = dialog.get_settings()
        self.assertEqual(settings["time_mode"], "none")
        self.assertNotIn("black_search_settings", settings)
        self.assertNotIn("white_search_settings", settings)
