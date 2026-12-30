import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from qt_test_support import capture_wdl_screenshot, destroy_widgets, run_events_for, wait_for_qt
from source.controller.analysis_controller import AnalysisEngine, AnalysisState
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.gui.analysis_settings_dialog import AnalysisSettingsDialog, load_analysis_settings, store_analysis_settings
from source.gui.kifu_dialogs import SaveChoice
from source.gui.main_window import MainWindow
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, PlacementOutputFormat, save_ki2
from test_analysis_session import HISTORY, history_replay
from test_ki2_reader import standard_document
from test_move_list_widget import theme_palette
from test_placement_files import placement_capture
from test_placement_record import standard_moves


ENGINE = Path(__file__).resolve().with_name("fixtures") / "analysis_gui_engine.py"
DEPTH = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 3)
INFINITE = AnalysisSearchSettings(AnalysisSearchMode.INFINITE)


def analysis_palette(dark: bool) -> QPalette:
    palette = theme_palette(dark=dark)
    if dark:
        for role, color in ((QPalette.ColorRole.Window, "#292b30"), (QPalette.ColorRole.Button, "#393d44"),
                            (QPalette.ColorRole.WindowText, "#eeeeef"), (QPalette.ColorRole.ButtonText, "#eeeeef"),
                            (QPalette.ColorRole.ToolTipBase, "#30333a"), (QPalette.ColorRole.ToolTipText, "#eeeeef")):
            palette.setColor(role, QColor(color))
    return palette


class AnalysisGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/meiryo.ttc"
        if font.is_file() and (font_id := QFontDatabase.addApplicationFont(str(font))) >= 0:
            cls.addClassCleanup(QFontDatabase.removeApplicationFont, font_id)
            cls.addClassCleanup(cls.app.setFont, QFont(cls.app.font()))
            cls.app.setFont(QFont("Meiryo UI", 9))

    def setUp(self):
        self.addCleanup(self.app.setPalette, QPalette(self.app.palette()))
        self.dark = os.environ.get("ROKU_ANALYSIS_TEST_THEME") == "dark"
        self.app.setPalette(analysis_palette(self.dark))
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="roku-analysis-gui-")))
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.log = self.root / "usi.txt"
        self.gate = self.root / "gate"
        self.window = MainWindow(kifu_settings=self.settings)
        self.window.resize(1140, 760)
        self.window.show()
        self.window.activateWindow()
        self.game = self.window.controller
        self.engine = self.window.analysis_controller
        self.panel = self.window.analysis_panel
        self.nav = self.window.analysis_navigation
        self.addCleanup(self.close_window)

    def commands(self, path=None):
        path = path or self.log
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=8), (self.engine.state, self.engine.error, self.commands()))

    def close_window(self):
        self.gate.touch()
        self.window.close()
        self.wait(lambda: not self.window.isVisible() and not self.engine.busy and not self.panel.busy
                  and not self.game._engines and not self.window._replay_preparation.busy)
        destroy_widgets(self.window, self.window.debug_window)

    def profile(self, mode="normal", log=None):
        return AnalysisEngine(sys._base_executable, ("-u", str(ENGINE), str(log or self.log), str(self.gate), mode))

    def enter(self, mode="normal", search=DEPTH):
        self.assertTrue(self.window.analysis_action.isEnabled())
        with patch.object(self.window, "_choose_analysis_settings", return_value=(self.profile(mode), search)):
            self.window.analysis_action.trigger()
        self.wait(lambda: self.window._analysis is not None and self.panel.isVisible())
        return self.window._analysis

    def leave(self):
        self.panel.close_button.click()
        self.wait(lambda: self.window._analysis is None and not self.engine.busy)

    def open_file(self, path, *, at=0):
        with patch.object(self.window.file_actions.dialogs, "choose_open", return_value=path):
            self.window.open_kifu_action.trigger()
        self.wait(lambda: self.window._replay is not None and self.window._replay_request is None)
        self.window.seek_replay(at)
        return self.window._replay

    def v2(self, *, plies=16, at=0):
        path = self.root / "original.ki2"
        save_ki2(Ki2SavePlan(history_replay(games_plies=plies).prepared.source, path, Ki2OutputFormat.ENRICHED))
        return self.open_file(path, at=at)

    def legacy(self, moves="", at=0):
        path = self.root / "legacy.ki2"
        path.write_bytes(standard_document(moves=moves).encode("cp932"))
        return self.open_file(path, at=at)

    def click_board(self, square):
        rect = self.window.board_widget.get_square_rect(square)
        self.assertIsNotNone(rect)
        QTest.mouseClick(self.window.board_widget, Qt.MouseButton.LeftButton, pos=rect.center())

    def click_hand(self, side, piece):
        stand = self.window.black_hand_stand if side == "black" else self.window.white_hand_stand
        layout = stand.piece_layout(piece)
        self.assertIsNotNone(layout)
        point = stand._transform().map_rect(layout.images[-1]).center().toPoint()
        QTest.mouseClick(stand, Qt.MouseButton.LeftButton, pos=point)

    def click_record_row(self, ply):
        moves = self.nav.move_list
        row = next(row for row in range(moves.count()) if moves.replay_ply_at(row) == ply)
        item = moves.item(row)
        moves.scrollToItem(item)
        QTest.mouseClick(moves.viewport(), Qt.MouseButton.LeftButton, pos=moves.visualItemRect(item).center())

    def test_compact_study_keeps_variation_and_keyboard_focus(self):
        self.v2(at=16)
        study = self.enter("long")
        self.wait(lambda: self.panel.table.rowCount() > 0)
        self.window.resize(640, 420)
        run_events_for(30)
        self.assertTrue(self.window.board_widget.isVisible())
        self.window.panel_button.click()
        self.assertTrue(self.panel.isVisible())
        self.panel.stop_button.click()
        self.wait(lambda: not self.engine.auto_search)
        self.window.panel_button.click()
        self.window.board_widget.setFocus()
        QTest.keyClick(self.window.board_widget, Qt.Key.Key_Left)
        self.assertEqual(study.session.record_ply, 16)
        self.window.page_button.click()
        self.nav.first_button.click()
        self.window.page_button.click()
        self.click_hand("black", "R")
        self.click_board("6f")
        self.assertEqual(study.session.variation, (Move(None, "6f", drop_piece="R"),))
        self.window.panel_button.click()
        self.window.resize(1100, 620)
        run_events_for(30)
        self.assertIs(self.window._analysis, study)
        self.assertEqual(study.session.variation, (Move(None, "6f", drop_piece="R"),))
        self.assertTrue(self.panel.isVisible())
        self.assertTrue(self.nav.move_list.isVisible())
        self.leave()
        self.assertEqual(self.window._replay.ply, 16)

    def test_startup_placement_flip_variation_replace_and_live_restore(self):
        original = self.game.capture_match_record()
        study = self.enter()
        self.wait(lambda: self.panel.table.rowCount() == 3)
        self.assertEqual(study.session.current.confirmed_plies, 0)
        self.assertIn("配置0手", self.nav.position_label.text())
        self.assertIs(self.window.search_splitter.widget(1), self.panel)
        self.assertEqual(self.panel.width(), self.window.search_splitter.widget(0).width())
        self.assertFalse(self.window.match_action.isEnabled())
        self.assertFalse(self.window.open_kifu_action.isEnabled())
        self.window.flip_board_action.trigger()
        self.assertTrue(self.window.board_widget.is_flipped())
        self.click_hand("black", "R")
        self.assertEqual(self.window.black_hand_stand.selected_piece, "R")
        self.click_board("6f")
        self.assertEqual(study.session.variation, (Move(None, "6f", drop_piece="R"),))
        self.assertNotIn("B", self.window.black_hand_stand.hands)
        self.assertIn("仮手順", self.nav.position_label.text())
        self.click_hand("white", "B")
        self.click_board("6a")
        self.nav.back_button.click()
        self.click_hand("white", "R")
        self.click_board("6a")
        self.assertEqual(study.session.variation[1], Move(None, "6a", drop_piece="R"))
        self.nav.return_button.click()
        self.assertIn("元棋譜", self.nav.position_label.text())
        self.leave()
        self.wait(lambda: self.window.search_splitter.sizes()[1] == 0)
        self.assertIs(self.window.search_splitter.widget(1), self.window.search_panel)
        self.assertEqual(self.game.capture_match_record(), original)
        self.assertTrue(self.window.board_widget.is_flipped())
        self.assertTrue(self.window.board_widget.input_enabled)
        self.assertTrue(self.window.clock_timer.isActive())

    def test_v2_entry_click_keys_retarget_stop_restart_and_restore_entry_cursor(self):
        replay = self.v2(at=10)
        study = self.enter("slow_stop", INFINITE)
        self.wait(lambda: self.panel.table.rowCount() == 2)
        pid = self.engine.pid
        self.click_record_row(11)
        self.wait(lambda: "stop" in self.commands())
        self.click_record_row(12)
        self.click_record_row(13)
        QTest.keyClick(self.nav.move_list, Qt.Key.Key_Right)
        self.assertEqual(study.session.record_ply, 14)
        self.assertEqual(self.panel.table.rowCount(), 0)
        self.gate.touch()
        self.wait(lambda: self.panel.table.rowCount() > 0)
        self.assertEqual(self.commands().count("go infinite"), 2)
        positions = [line for line in self.commands() if line.startswith("position ")]
        self.assertEqual([len(line.partition(" moves ")[2].split()) for line in positions], [10, 14])
        self.assertNotIn("999", self.panel.table.item(0, 2).text())
        self.assertEqual(self.engine.pid, pid)
        self.panel.stop_button.click()
        self.wait(lambda: self.engine.state is AnalysisState.STOPPED)
        self.nav.back_button.click()
        run_events_for(130)
        self.assertEqual(self.commands().count("go infinite"), 2)
        self.assertEqual(study.session.record_ply, 13)
        self.panel.start_button.click()
        self.wait(lambda: self.commands().count("go infinite") == 3)
        self.leave()
        self.assertIs(self.window._replay, replay)
        self.assertEqual(replay.ply, 10)
        self.assertEqual(self.window.board_widget._board, replay.frame.board_for_display())
        self.assertFalse(self.window.board_widget.input_enabled)
        QTest.keyClick(self.window.replay_panel.move_list, Qt.Key.Key_Right)
        self.assertEqual(replay.ply, 11)

    def test_rrkifu_pv_crosses_placement_boundary_and_adopts_only_played_prefix(self):
        path = self.root / "placement.rrkifu"
        save_ki2(Ki2SavePlan(placement_capture(standard_moves()[:11]), path, PlacementOutputFormat.JSON))
        replay = self.open_file(path, at=11)
        study = self.enter("bad_tail", INFINITE)
        self.wait(lambda: self.panel.table.rowCount() == 2 and "変換中" not in self.panel.table.item(0, 4).text())
        self.assertIn("2 / 3", self.panel.stats.text())
        root = study.session.current
        self.panel.preview_button.click()
        frozen = study.preview
        self.assertIsNotNone(frozen)
        self.wait(lambda: self.engine.state is AnalysisState.STOPPED)
        self.assertEqual(self.commands().count("go infinite"), 1)
        self.assertIn("不正", self.nav.diagnostic.text())
        self.nav.next_button.click()
        self.assertEqual(study.preview_ply, 1)
        self.assertIn("対局0手", self.nav.position_label.text())
        self.assertIs(study.preview, frozen)
        self.assertIs(study.session.current, root)
        self.assertFalse(self.window.board_widget.input_enabled)
        self.nav.adopt_button.click()
        self.wait(lambda: self.commands().count("go infinite") == 2)
        self.assertEqual(study.session.current.position, frozen.position_at(1))
        self.assertEqual(len(study.session.variation), 1)
        self.assertEqual(replay.ply, 11)
        self.assertTrue(self.window.board_widget.input_enabled)

    def test_leaving_study_releases_hidden_variation_and_preview_rows(self):
        replay = self.v2(plies=16)
        study = self.enter("normal", INFINITE)
        self.wait(lambda: self.panel.preview_button.isEnabled() and self.panel._batch_ready)
        self.panel.preview_button.click()
        self.assertIsNotNone(study.preview)
        self.assertGreater(self.nav.move_list.count(), replay.total_plies)
        self.leave()
        self.assertIsNone(self.nav._preview)
        self.assertFalse(self.nav._extra_rows)
        self.assertEqual(self.nav.move_list.count(), 0)
        self.assertIs(self.window._replay, replay)
        moves = self.window.replay_panel.move_list
        self.assertEqual(moves.replay_ply_at(moves.currentRow()), replay.ply)

    def test_old_ki2_board_promotion_drop_and_save_original_record(self):
        replay = self.legacy()
        study = self.enter()
        self.wait(lambda: self.engine.state is AnalysisState.COMPLETE)
        self.assertTrue(any(command.startswith("position sfen ") and command.endswith(" b - 13") for command in self.commands()))
        for from_square, to_square in (("3e", "3d"), ("3b", "3c"), ("3d", "3c"), ("1b", "1c")):
            self.click_board(from_square)
            self.click_board(to_square)
        self.click_board("3c")
        self.click_board("3b")
        self.assertTrue(self.window.promotion_widget.isVisible())
        QTest.mouseClick(self.window.no_promote_button, Qt.MouseButton.LeftButton)
        self.assertEqual(study.session.variation[-1], Move("3c", "3b"))
        self.nav.back_button.click()
        self.click_board("3c")
        self.click_board("3b")
        self.assertTrue(self.window.promotion_widget.isVisible())
        QTest.mouseClick(self.window.promote_button, Qt.MouseButton.LeftButton)
        self.assertEqual(self.window.board_widget._board["3b"], "+P")
        self.click_board("2b")
        self.click_board("2c")
        self.click_hand("black", "P")
        self.click_board("3d")
        self.assertEqual(study.session.variation[-1], Move(None, "3d", drop_piece="P"))
        self.assertEqual(replay.prepared.record.moves, ())
        destination = self.root / "copy.ki2"
        with patch.object(self.window.file_actions.dialogs, "choose_save",
                          return_value=SaveChoice(str(destination), Ki2OutputFormat.BASIC)):
            self.window.save_kifu_action.trigger()
            self.wait(lambda: destination.exists() and not self.window.file_actions.saves.busy)
        loaded = load_ki2(destination)
        self.assertEqual(loaded.record.moves, replay.prepared.record.moves)
        self.assertEqual(loaded.record.initial_position, replay.prepared.record.initial_position)

    def test_multipv_partial_rows_details_and_score_perspective(self):
        self.v2(at=13)
        study = self.enter("partial")
        self.wait(lambda: self.engine.state is AnalysisState.COMPLETE and self.panel.table.rowCount() == 3
                  and "変換中" not in self.panel.table.item(0, 4).text())
        table = self.panel.table
        self.assertEqual(table.item(0, 2).text(), "≤ −120 cp")
        self.assertEqual(table.item(0, 3).text(), "15")
        self.assertEqual(table.item(1, 2).text(), "評価値未取得")
        self.assertIn("先手詰み3手", table.item(2, 2).text())
        self.assertIn("ノード 20,100", self.panel.stats.text())
        table.selectRow(1)
        details = self.panel.detail_text()
        self.assertIn("NPS 100,500", details)
        self.assertIn("元のUSI", details)
        self.assertIn("score cp 777", details)
        table.selectRow(0)
        self.panel.preview_button.click()
        self.assertEqual(study.preview.tokens[0], HISTORY[13])

    def test_single_pv_fallback_and_maximum_rows_after_engine_settings_change(self):
        self.enter("single")
        self.wait(lambda: self.panel.table.rowCount() == 1 and self.engine.state is AnalysisState.COMPLETE)
        self.assertIn("MultiPV未対応", self.panel.stats.text())
        new_log = self.root / "new-engine.txt"
        with patch.object(self.window, "_choose_analysis_settings", return_value=(
            self.profile(log=new_log), AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 2, 8),
        )):
            self.panel.settings_button.click()
        self.wait(lambda: self.panel.table.rowCount() == 8 and self.engine.state is AnalysisState.COMPLETE)
        self.assertEqual(self.commands()[-1], "quit")
        self.assertIn("setoption name MultiPV value 8", self.commands(new_log))

    def test_analysis_unavailable_during_play_pause_and_engine_recovery(self):
        old_log = self.root / "match-usi.txt"
        profile = self.profile("slow_stop", log=old_log)

        def worker(side, engine_path, **kwargs):
            return AIWorker(side, engine_path, **kwargs, arguments=profile.arguments,
                            timeouts=EngineTimeouts(stop_ms=1900))

        with patch("source.controller.game_controller.AIWorker", worker):
            self.game.new_game_from_settings({"black_player": "Human", "white_player": "AI",
                                              "white_engine_path": profile.path, "show_game_result": False})
            self.wait(lambda: self.game.match_controller.current_player().is_human
                      and self.game.match_controller.state.value == "wait_human")
            self.assertFalse(self.window.analysis_action.isEnabled())
            self.assertFalse(self.window.request_analysis())
            self.assertTrue(self.game.pause_match())
            self.window._update_match_actions()
            self.assertFalse(self.window.request_analysis())
            self.game.interrupt_match()
            self.window._update_match_actions()
            self.assertFalse(self.window.request_analysis())
            self.wait(lambda: self.window.analysis_action.isEnabled())

    def test_ended_match_direct_entry_and_return_preserve_game_clock_and_result(self):
        self.game.new_game_from_settings({"black_player": "Human", "white_player": "Human", "time_mode": "main_time",
                                         "main_time_min": 10, "show_game_result": False})
        self.assertTrue(self.game.submit_human_move(Move(None, "1f", drop_piece="N")))
        self.game.interrupt_match()
        original = self.game.capture_match_record()
        clock = self.game.match_clock.snapshot_remaining()
        result, evaluation = self.game.game_result, self.game.evaluation_history()
        self.wait(self.window.analysis_action.isEnabled)
        study = self.enter()
        self.assertEqual(study.session.record_ply, 1)
        self.nav.first_button.click()
        self.click_hand("black", "K")
        self.click_board("6f")
        self.leave()
        self.assertIsNone(self.window._replay)
        self.assertEqual(self.game.capture_match_record(), original)
        self.assertEqual(self.game.match_clock.snapshot_remaining(), clock)
        self.assertIs(self.game.game_result, result)
        self.assertEqual(self.game.evaluation_history(), evaluation)
        self.assertFalse(self.window.file_actions.saves.busy)

    def test_failure_can_leave_and_closing_app_reaps_active_analysis(self):
        self.enter("crash")
        self.wait(lambda: self.engine.state is AnalysisState.FAILED and not self.engine.busy)
        self.assertIn("エンジン", self.panel.status.text())
        self.assertEqual(self.panel.table.rowCount(), 0)
        self.leave()
        self.enter(search=INFINITE)
        self.wait(lambda: "go infinite" in self.commands())
        self.window.close()
        self.wait(lambda: not self.window.isVisible() and not self.engine.busy and not self.panel.busy)
        self.assertEqual(self.commands()[-2:], ["stop", "quit"])
        self.assertTrue(self.game.match_controller.is_unstarted)

    def test_long_pv_and_compact_full_width_layout_in_current_theme(self):
        self.v2(at=16)
        study = self.enter("long")
        self.wait(lambda: self.panel.table.rowCount() == 3 and "保持上限" in self.panel.table.item(0, 4).toolTip())
        self.window.resize(830, 525)
        self.wait(lambda: self.window.width() == 830 and self.panel.table.height() >= 75)
        self.assertEqual(self.panel.width(), self.window.search_splitter.widget(0).width())
        self.assertGreater(self.window.board_widget.width(), 250)
        self.assertTrue(self.nav.next_button.isVisible())
        self.assertTrue(self.panel.close_button.isVisible())
        self.assertIsNone(self.panel.table.item(0, 4).data(Qt.ItemDataRole.ForegroundRole))
        self.assertEqual(self.panel.table.palette().color(QPalette.ColorRole.Base),
                         analysis_palette(self.dark).color(QPalette.ColorRole.Base))
        if (scale := os.environ.get("QT_SCALE_FACTOR")) in {"1", "1.25", "1.5", "2"}:
            self.assertAlmostEqual(self.window.devicePixelRatioF(), float(scale))
        self.panel.preview_button.click()
        self.assertEqual(len(study.preview.steps), 256)
        self.nav.last_button.click()
        self.assertEqual(study.preview_ply, 256)
        self.assertIn("保持上限", self.nav.diagnostic.text())
        self.window.flip_board_action.trigger()
        self.assertTrue(self.window.board_widget.is_flipped())

    def test_wdl_gui_study_keeps_long_pv_and_wdl_on_the_same_row_and_root(self):
        self.v2(at=16)
        study = self.enter("wdl_long")
        table = self.panel.table
        self.wait(lambda: table.rowCount() == 3 and "保持上限" in table.item(0, 4).toolTip())
        self.assertEqual(table.item(0, 5).text(), "64.0%")
        self.assertEqual(table.item(0, 2).text(), "評価値未取得")
        self.assertEqual(table.item(1, 5).text(), "—")
        self.assertEqual(table.item(2, 5).text(), "◆ 0.0%")
        self.assertIn("decisive-v1", table.item(2, 5).toolTip())
        self.assertIn("引き分け確率 12.0%", table.item(0, 5).toolTip())
        self.assertNotIn("+403 cp", self.panel.detail_text().splitlines()[0])
        self.panel.preview_button.click()
        self.assertEqual(len(study.preview.steps), 256)
        self.nav.next_button.click()
        self.assertEqual(study.preview_ply, 1)
        self.assertEqual(table.item(0, 5).text(), "64.0%")
        self.assertIn("起点の候補", self.panel.status.text())
        self.assertIn("通算16手確定", self.panel.detail_text())
        capture_wdl_screenshot(self.window, "03-study-candidates")
        self.window.resize(830, 525)
        self.assertTrue(self.panel.close_button.isVisible())
        self.assertFalse(self.window.grab().isNull())
        self.nav.return_button.click()
        self.click_record_row(13)
        self.wait(lambda: table.rowCount() == 3 and "通算13手確定" in table.item(0, 5).toolTip())
        self.assertEqual(table.item(0, 5).text(), "24.0%")

    def test_settings_dialog_switches_modes_validates_path_and_persists_separately(self):
        profile, defaults = load_analysis_settings(self.settings)
        self.assertEqual((profile.path, defaults.value, defaults.multipv), ("", 1000, 3))
        dialog = AnalysisSettingsDialog(self.window, profile, defaults)
        self.addCleanup(destroy_widgets, dialog)
        dialog.mode.setCurrentIndex(dialog.mode.findData("infinite"))
        self.assertFalse(dialog.value.isEnabled())
        dialog.mode.setCurrentIndex(dialog.mode.findData("nodes"))
        dialog.value.setValue(123)
        dialog.mode.setCurrentIndex(dialog.mode.findData("movetime"))
        self.assertEqual(dialog.value.value(), 1000)
        dialog.mode.setCurrentIndex(dialog.mode.findData("nodes"))
        self.assertEqual(dialog.value.value(), 123)
        dialog._apply()
        self.assertIsNone(dialog.selection)
        dialog.engine_path.setText(sys._base_executable)
        dialog.multipv.setValue(8)
        dialog._apply()
        store_analysis_settings(self.settings, *dialog.selection)
        engine, saved = load_analysis_settings(self.settings)
        self.assertEqual(engine.path, sys._base_executable)
        self.assertEqual((saved.mode, saved.value, saved.multipv), (AnalysisSearchMode.NODES, 123, 8))
