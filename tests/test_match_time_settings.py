import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox

from experimental_wdl_support import mock_experimental_manifest
from qt_test_support import destroy_widgets, wait_for_qt
from test_analysis_gui import analysis_palette
from test_experimental_wdl import mock_history, reference_manifest
from source.controller.end_settings import Adjudication, EndSettings
from source.controller.game_controller import GameController
from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason
from source.core.move import Move
from source.engine.search_limits import SearchMode, SearchSettings, build_search_limits
from source.gui.main_window import MainWindow
from source.gui.match_setting_dialog import MatchSettingDialog
from source.kifu.ki2_reader import parse_ki2
from source.kifu.ki2_writer import Ki2SavePlan, render_ki2
from source.kifu.model import ClockMode
from source.kifu.placement_file import encode_placement_file, parse_placement_file


class MatchTimeSettingsTest(unittest.TestCase):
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
        self.time = self.dialog.time_settings

    def mode(self, mode):
        self.time.mode_combo.setCurrentIndex(self.time.mode_combo.findData(mode))

    def inputs(self, field, scope="common"):
        return self.time._rows[field, scope][1]

    def values(self, field, scope="common"):
        return tuple(spin.value() for spin in self.inputs(field, scope))

    def humans(self):
        self.dialog.black_human_radio.setChecked(True)
        self.dialog.white_human_radio.setChecked(True)

    def test_four_modes_show_only_active_rows_and_time_loss_checkbox(self):
        self.dialog.show()
        self.app.processEvents()
        modes = (
            ("none", "時間制限なし", ()),
            ("main_time", "持ち時間のみ", ("main_time",)),
            ("byoyomi", "秒読み（持ち時間なし）", ("byoyomi",)),
            ("increment", "1手ごとの加算（フィッシャー）", ("main_time", "increment")),
        )
        combo = self.time.mode_combo
        self.assertEqual(combo.count(), len(modes))
        QTest.keyClick(combo, Qt.Key.Key_Home)
        for index, (mode, label, fields) in enumerate(modes):
            with self.subTest(mode=mode):
                self.assertEqual((combo.currentData(), combo.currentText()), (mode, label))
                self.assertEqual(self.time.common_check.isVisible(), bool(fields))
                self.assertEqual(self.time.lose_on_time_check.isVisible(), bool(fields))
                for common in (True, False) if fields else (True,):
                    if self.time.common_check.isChecked() != common:
                        QTest.keyClick(self.time.common_check, Qt.Key.Key_Space)
                    scopes = ("common",) if common else ("black", "white")
                    expected = {(field, scope) for field in fields for scope in scopes}
                    self.app.processEvents()
                    visible = {key for key, (row, _) in self.time._rows.items() if row.isVisible()}
                    enabled = {key for key, (row, _) in self.time._rows.items() if row.isEnabled()}
                    self.assertEqual(visible, expected)
                    self.assertEqual(enabled, expected)
                    for key in visible:
                        row, spins = self.time._rows[key]
                        self.assertTrue(all(row.rect().contains(spin.geometry()) for spin in spins))
                if index + 1 < len(modes):
                    QTest.keyClick(combo, Qt.Key.Key_Down)

    def test_fischer_individual_rows_and_tab_order_are_grouped_by_player(self):
        self.mode("increment")
        self.time.common_check.setChecked(False)
        self.dialog.show()
        self.app.processEvents()

        expected = (
            ("main_time", "black"), ("increment", "black"),
            ("main_time", "white"), ("increment", "white"),
        )
        visible = [
            (row.geometry().top(), key)
            for key, (row, _) in self.time._rows.items()
            if row.isVisible()
        ]
        self.assertEqual(tuple(key for _, key in sorted(visible)), expected)

        self.time.common_check.setFocus()
        inputs = [spin for key in expected for spin in self.inputs(*key)]
        for field in (*inputs, self.time.lose_on_time_check):
            QTest.keyClick(self.dialog.focusWidget(), Qt.Key.Key_Tab)
            focused = self.dialog.focusWidget()
            self.assertTrue(focused is field or field.isAncestorOf(focused), field.accessibleName())

    def test_spin_units_limits_and_step_are_preserved(self):
        for field, expected in (
            ("main_time", ((99, 1, " 時間"), (59, 1, " 分"))),
            ("byoyomi", ((59, 1, " 分"), (59, 1, " 秒"), (999, 100, " ms"))),
            ("increment", ((59, 1, " 分"), (59, 1, " 秒"), (999, 100, " ms"))),
        ):
            for scope in ("common", "black", "white"):
                with self.subTest(field=field, scope=scope):
                    spins = self.inputs(field, scope)
                    self.assertTrue(all(spin.minimum() == 0 for spin in spins))
                    self.assertEqual(tuple((spin.maximum(), spin.singleStep(), spin.suffix())
                                           for spin in spins), expected)
        self.mode("byoyomi")
        milliseconds = self.inputs("byoyomi")[2]
        QTest.keyClick(milliseconds, Qt.Key.Key_Up)
        self.assertEqual(milliseconds.value(), 100)

    def test_common_copies_to_unedited_seats_and_never_overwrites_edited_pair(self):
        self.inputs("main_time")[1].setValue(12)
        self.time.common_check.setChecked(False)
        self.assertEqual([self.values("main_time", side) for side in ("black", "white")], [(0, 12)] * 2)
        self.inputs("main_time", "black")[1].setValue(0)
        self.inputs("main_time", "white")[1].setValue(18)
        self.time.common_check.setChecked(True)
        self.assertEqual(self.values("main_time"), (0, 12))
        self.inputs("main_time")[1].setValue(25)
        self.time.common_check.setChecked(False)
        self.assertEqual(self.values("main_time", "black"), (0, 0))
        self.assertEqual(self.values("main_time", "white"), (0, 18))

    def test_individual_copies_black_value_into_unedited_common_inputs(self):
        self.time.common_check.setChecked(False)
        self.inputs("main_time", "black")[1].setValue(7)
        self.inputs("main_time", "white")[1].setValue(8)
        self.time.common_check.setChecked(True)
        self.assertEqual(self.values("main_time"), (0, 7))
        self.inputs("main_time")[1].setValue(9)
        self.time.common_check.setChecked(False)
        self.inputs("main_time", "black")[1].setValue(11)
        self.time.common_check.setChecked(True)
        self.assertEqual(self.values("main_time"), (0, 9))

    def test_mode_changes_preserve_time_fields_and_share_main_time_with_fischer(self):
        self.inputs("main_time")[1].setValue(14)
        self.mode("increment")
        self.assertEqual(self.values("main_time"), (0, 14))
        self.inputs("increment")[2].setValue(321)
        self.time.common_check.setChecked(False)
        self.inputs("increment", "white")[2].setValue(654)
        self.mode("byoyomi")
        self.assertFalse(self.time.common_check.isChecked())
        self.inputs("byoyomi", "black")[1].setValue(11)
        self.mode("none")
        self.mode("increment")
        self.assertEqual(self.values("increment", "white"), (0, 1, 654))
        self.assertEqual(self.values("main_time", "white"), (0, 14))
        self.mode("byoyomi")
        self.assertEqual(self.values("byoyomi", "black"), (0, 11, 0))
        self.mode("main_time")
        self.time.common_check.setChecked(True)
        self.assertEqual(self.values("main_time"), (0, 14))

    def test_hidden_time_fields_do_not_reach_match_settings(self):
        self.humans()
        self.time.lose_on_time_check.setChecked(True)
        self.inputs("main_time")[1].setValue(23)
        self.mode("byoyomi")
        settings = self.dialog.get_settings()
        self.assertNotIn("black_main_time_min", settings)
        self.assertNotIn("black_increment_ms", settings)
        self.assertEqual(MatchClock(settings).turn_budget_ms("white"), 5000)
        self.mode("none")
        self.assertEqual(self.time.settings(), {"time_mode": "none", "lose_on_time": False})
        self.assertTrue(self.time.lose_on_time_check.isChecked())
        self.mode("main_time")
        self.assertTrue(self.dialog.get_settings()["lose_on_time"])
        self.assertEqual(self.dialog.get_settings()["black_main_time_min"], 23)

    def test_legacy_clock_keys_and_mixed_common_settings_keep_both_budgets(self):
        for old, expected in (
            ({"time_mode": "increment", "main_time_common": True, "main_time_hour": 1, "main_time_min": 2,
              "increment_common": False, "increment_sec": 3, "white_increment_ms": 4123}, (3_723_000, 3_724_123)),
            ({"time_mode": "increment", "main_time_common": False, "black_main_time_min": 2, "main_time_min": 3,
              "increment_common": True, "increment_ms": 501, "increment_sec": 9}, (120_501, 180_501)),
            ({"time_mode": "byoyomi", "black_byoyomi_ms": 125, "byoyomi_ms": 789,
              "white_byoyomi_sec": 3}, (125, 789)),
            ({"time_mode": "byoyomi", "byoyomi_sec": 2, "white_byoyomi_sec": 3}, (2000, 3000)),
        ):
            with self.subTest(old=old):
                self.time.load_settings(old)
                self.assertFalse(self.time.common_check.isChecked())
                new = self.dialog.get_settings()
                before, after = MatchClock(old), MatchClock(new)
                for index, seat in enumerate(("black", "white")):
                    self.assertEqual(after.turn_budget_ms(seat), expected[index])
                    self.assertEqual(build_search_limits(before, seat), build_search_limits(after, seat))
                self.time.common_check.setChecked(True)
                self.time.common_check.setChecked(False)
                self.assertEqual(self.dialog.get_settings(), new)

    def test_clock_budget_and_usi_commands_for_all_modes(self):
        for mode, values, budgets, commands in (
            ("none", {}, (None, None), ("go nodes 317", "go depth 7")),
            ("main_time", {"black_main_time_min": 1, "white_main_time_min": 2}, (60_000, 120_000),
             ("go btime 60000 wtime 120000 byoyomi 0",) * 2),
            ("byoyomi", {"black_byoyomi_ms": 750, "white_byoyomi_ms": 2500}, (750, 2500),
             ("go btime 0 wtime 0 byoyomi 750", "go btime 0 wtime 0 byoyomi 2500")),
            ("increment", {"black_main_time_min": 1, "black_increment_ms": 333, "white_increment_ms": 222},
             (60_333, 222), ("go btime 60000 wtime 0 binc 333 winc 222",) * 2),
        ):
            with self.subTest(mode=mode):
                self.time.load_settings(values | {"time_mode": mode, "lose_on_time": True})
                self.dialog.search_common_check.setChecked(False)
                for side, fixed in (("black", SearchMode.NODES), ("white", SearchMode.DEPTH)):
                    _, combo, inputs = self.dialog._search_rows[side]
                    if mode == "none":
                        inputs[fixed].setText("317" if side == "black" else "7")
                    combo.setCurrentIndex(combo.findData(fixed if mode == "none" else SearchMode.CLOCK))
                settings = self.dialog.get_settings()
                clock = MatchClock(settings)
                for index, side in enumerate(("black", "white")):
                    self.assertEqual(clock.turn_budget_ms(side), budgets[index])
                    self.assertEqual(build_search_limits(clock, side, settings[f"{side}_search_settings"])[0],
                                     commands[index])
                self.assertEqual(clock.lose_on_time, mode != "none")

    def test_zero_and_exact_time_loss_boundaries_and_fallback_from_ui(self):
        for values, budget in (({"time_mode": "main_time"}, 0), ({"time_mode": "byoyomi"}, 0),
                               ({"time_mode": "increment", "increment_ms": 125}, 125)):
            with self.subTest(values=values):
                self.time.load_settings(values | {"lose_on_time": True})
                now = Mock(return_value=0.0)
                clock = MatchClock(self.dialog.get_settings(), now=now)
                clock.start_turn("black")
                self.assertFalse(clock.is_current_turn_timeout(elapsed_ms=budget))
                self.assertTrue(clock.is_current_turn_timeout(elapsed_ms=budget + 1))
                self.time.lose_on_time_check.setChecked(False)
                clock = MatchClock(self.dialog.get_settings(), now=now)
                clock.start_turn("black")
                now.return_value = (budget + 1) / 1000
                self.assertFalse(clock.finish_turn("black").timed_out)
                if budget == 0:
                    go, _, reason = build_search_limits(clock, "black")
                    self.assertEqual(go, "go movetime 300")
                    self.assertIn("0ms", reason)

    def test_fischer_balance_survives_pause_resume_and_undo(self):
        self.humans()
        self.time.load_settings({"time_mode": "increment", "increment_ms": 1500, "lose_on_time": True})
        now = Mock(return_value=0.0)
        with patch("source.controller.match_clock.time", SimpleNamespace(perf_counter=now)):
            game = GameController(Mock(spec=[]))
            game.new_game_from_settings(self.dialog.get_settings())
            match, clock = game.match_controller, game.match_clock
            self.assertEqual(clock.turn_budget_ms("black"), 1500)
            now.return_value = 0.25
            self.assertTrue(game.pause_match())
            now.return_value = 10.0
            self.assertEqual(clock.visible_remaining_ms("black"), 1250)
            self.assertTrue(game.resume_match())
            now.return_value = 10.25
            self.assertTrue(game.submit_human_move(Move(None, "6f", drop_piece="K")))
            self.assertEqual(clock.remaining_ms["black"], 1000)
            self.assertEqual(match.undo_moves(1), 1)
            self.assertEqual(clock.remaining_ms, {"black": 0, "white": 0})
            self.assertEqual(clock.turn_budget_ms("black"), 1500)

    def test_adjudicated_rematch_and_swap_get_fresh_gui_clock_values(self):
        self.humans()
        self.time.load_settings({"time_mode": "increment", "black_main_time_min": 1, "white_main_time_min": 2,
                                 "black_increment_ms": 100, "white_increment_ms": 375})
        self.dialog.restart_mode_combo.setCurrentIndex(self.dialog.restart_mode_combo.findData(True))
        self.dialog.black_name_edit.setText("A")
        self.dialog.white_name_edit.setText("B")
        for adjudication, budgets, name in (
            (Adjudication.RESTART, (60_100, 120_375), "A"),
            (Adjudication.SWAP, (120_375, 60_100), "B"),
        ):
            with self.subTest(adjudication=adjudication):
                combo = self.dialog.repetition_adjudication_combo
                combo.setCurrentIndex(combo.findData(adjudication))
                game = GameController(Mock(spec=[]))
                game.new_game_from_settings(self.dialog.get_settings())
                match = game.match_controller
                game.match_clock.remaining_ms["black"] = 29
                match._adjudicate(EndReason.REPETITION, adjudication)
                self.assertTrue(wait_for_qt(lambda: bool(game.finished_matches), seconds=1))
                self.assertEqual(tuple(game.match_clock.turn_budget_ms(side) for side in ("black", "white")),
                                 budgets)
                self.assertEqual(game.save_name_parts()[1], name)

    def test_untimed_legacy_record_retains_old_time_loss_flag(self):
        self.humans()
        game = GameController(Mock(spec=[]))
        game.new_game_from_settings(self.dialog.get_settings() | {"time_mode": "none", "lose_on_time": True})
        record = game.capture_match_record().record
        rrkifu = parse_placement_file(encode_placement_file(record)).record
        for move in mock_history()[:12]:
            self.assertTrue(game.submit_human_move(move))
        data = render_ki2(Ki2SavePlan(game.capture_match_record(), Path("legacy.ki2")))
        ki2 = parse_ki2(data.decode("cp932")).record
        for loaded in (rrkifu, ki2):
            self.assertIs(loaded.metadata.clock_settings.mode, ClockMode.NONE)
            self.assertIs(loaded.metadata.clock_settings.lose_on_time, True)

    def test_wdl_switching_clock_preserves_normal_search_and_manifest_checks(self):
        root = Path(self.enterContext(TemporaryDirectory(prefix="roku-time-wdl-")))
        end = EndSettings.from_mapping(self.dialog._get_end_settings())
        path, _, _ = mock_experimental_manifest(root, end=end)
        manifest = reference_manifest(path)
        _, combo, inputs = self.dialog._search_rows["common"]
        combo.setCurrentIndex(combo.findData(SearchMode.NODES))
        inputs[SearchMode.NODES].setText("12000")
        self.time.lose_on_time_check.setChecked(True)
        self.mode("increment")
        self.inputs("increment")[2].setValue(999)
        with patch("source.gui.match_setting_dialog.load_experimental_manifest", return_value=manifest):
            self.dialog.set_experimental_manifest(path)
        self.dialog.experimental_preset_check.setChecked(True)
        self.dialog.accept()
        self.assertEqual(self.dialog.result(), QDialog.DialogCode.Rejected)
        self.assertIn("時間制限なし", self.dialog.experimental_wdl_note.text())
        self.mode("none")
        settings = self.dialog.get_settings()
        self.assertFalse(settings["lose_on_time"])
        self.assertNotIn("black_increment_ms", settings)
        self.assertEqual(settings["black_search_settings"].value, 12_000)
        self.assertEqual(manifest.match_problem(settings, end), "")
        _, black_mode, black_inputs = self.dialog._search_rows["black"]
        black_mode.setCurrentIndex(black_mode.findData(SearchMode.NODES))
        black_inputs[SearchMode.NODES].setText("12000")
        self.dialog.white_human_radio.setChecked(True)
        self.dialog.accept()
        self.assertIn("AI同士", self.dialog.experimental_wdl_note.text())
        self.dialog.white_engine_radio.setChecked(True)
        self.dialog.continuous_check.setChecked(True)
        self.dialog.accept()
        self.assertIn("連続対局", self.dialog.experimental_wdl_note.text())
        self.dialog.continuous_check.setChecked(False)
        self.dialog.accept()
        self.assertEqual(self.dialog.result(), QDialog.DialogCode.Accepted)
        self.assertFalse(self.dialog.experimental_wdl_check.isChecked())


class MatchSettingsAcceptanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="roku-match-settings-")))
        self.preferences = QSettings(str(self.root / "prefs.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=self.preferences)
        self.addCleanup(self.close)
        self.dialog = self.window.match_setting_dialog
        self.time = self.dialog.time_settings
        self.start, self.cancel = (self.dialog.findChild(QDialogButtonBox).button(button) for button in
                                   (QDialogButtonBox.StandardButton.Ok, QDialogButtonBox.StandardButton.Cancel))

    def close(self):
        with patch.object(self.window.file_actions.dialogs, "choose_exit", return_value="cancel"):
            self.window.close()
        destroy_widgets(self.window, self.window.debug_window)

    def edit(self, action):
        errors = []

        def interact():
            try:
                action()
            except BaseException as exc:
                errors.append(exc)
                self.dialog.reject()

        QTimer.singleShot(0, interact)
        self.window._on_match_clicked()
        if errors:
            raise errors[0]

    def choose(self, mode):
        self.time.mode_combo.setCurrentIndex(self.time.mode_combo.findData(mode))

    def start_human_match(self):
        self.dialog.black_human_radio.setChecked(True)
        self.dialog.white_human_radio.setChecked(True)
        self.dialog.black_name_edit.setText("対局者A")
        self.choose("increment")
        self.time._rows["increment", "common"][1][2].setValue(321)
        self.start.click()

    def test_cancel_escape_and_window_close_restore_last_accepted_draft(self):
        self.edit(self.start_human_match)
        previous = self.time.capture_draft()
        match_id = self.window.controller.match_controller.match_id
        engine = str(self.root / "chosen.exe")
        for exit_action in (self.cancel.click, lambda: QTest.keyClick(self.dialog, Qt.Key.Key_Escape),
                            self.dialog.close):
            with self.subTest(exit_action=exit_action):
                def change():
                    self.choose("byoyomi")
                    self.time.common_check.setChecked(False)
                    self.time._rows["byoyomi", "black"][1][1].setValue(25)
                    self.time.lose_on_time_check.setChecked(True)
                    self.dialog.black_name_edit.setText("下書き")
                    _, combo, inputs = self.dialog._search_rows["black"]
                    combo.setCurrentIndex(combo.findData(SearchMode.DEPTH))
                    inputs[SearchMode.DEPTH].setText("17")
                    with patch("source.gui.match_setting_dialog.QFileDialog.getOpenFileName",
                               return_value=(engine, "")):
                        self.dialog._select_engine_file(self.dialog.black_engine_combo)
                    self.dialog.tabs.setCurrentWidget(self.dialog.details_tab)
                    self.dialog.mutual_entry_check.setChecked(True)
                    self.dialog.mutual_entry_plies_edit.setText("37")
                    exit_action()

                self.edit(change)
                self.assertEqual(self.time.capture_draft(), previous)
                self.assertEqual(self.dialog.black_name_edit.text(), "対局者A")
                self.assertFalse(self.dialog.mutual_entry_check.isChecked())
                self.assertEqual(self.dialog.mutual_entry_plies_edit.text(), "20")
                self.assertEqual(self.dialog.black_engine_combo.currentText(), "")
                self.assertNotEqual(self.dialog.black_engine_combo.findText(engine), -1)
                _, combo, inputs = self.dialog._search_rows["black"]
                self.assertIs(combo.currentData(), SearchMode.CLOCK)
                self.assertEqual(inputs[SearchMode.DEPTH].text(), "4")
                self.assertEqual(self.window.controller.match_controller.match_id, match_id)

    def test_invalid_start_keeps_draft_and_corrected_start_commits_it(self):
        def correct():
            self.choose("none")
            _, combo, inputs = self.dialog._search_rows["common"]
            combo.setCurrentIndex(combo.findData(SearchMode.MOVETIME))
            inputs[SearchMode.MOVETIME].setText("invalid")
            self.start.click()
            self.assertTrue(self.dialog.isVisible())
            self.assertIn("思考時間", self.dialog.search_error_label.text())
            self.assertEqual(self.time.mode, "none")
            self.assertEqual(inputs[SearchMode.MOVETIME].text(), "invalid")
            self.start_human_match()

        self.edit(correct)
        self.assertTrue(self.window.controller.match_controller.started_explicitly)
        self.assertEqual(self.window.controller.match_clock.turn_budget_ms("black"), 601_321)
        self.assertEqual(self.time.mode, "increment")
        self.assertFalse(any("clock" in key.lower() or "search" in key.lower()
                             for key in self.preferences.allKeys()))

    def test_cancelled_capacity_confirmation_discards_the_accepted_dialog_edit(self):
        original = self.time.capture_draft()
        match_id = self.window.controller.match_controller.match_id
        saved = self.preferences.allKeys()
        with patch.object(self.window, "_confirm_autosave_capacity", return_value=False):
            self.edit(self.start_human_match)
        self.assertEqual(self.time.capture_draft(), original)
        self.assertEqual(self.dialog.black_name_edit.text(), "")
        self.assertEqual(self.window.controller.match_controller.match_id, match_id)
        self.assertEqual(self.preferences.allKeys(), saved)
