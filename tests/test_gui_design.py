"""Main-window layout and input across desktop and compact sizes."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QFont, QFontDatabase, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from qt_test_support import destroy_widgets, run_events_for, wait_for_qt
from source.controller.match_controller import GameState
from source.engine.usi_parser import move_from_usi
from source.gui.main_window import MainWindow
from test_analysis_gui import analysis_palette
from test_analysis_session import MATE_HISTORY


class MainLayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(self.app.setPalette, QPalette(self.app.palette()))
        self.addCleanup(self.app.setFont, QFont(self.app.font()))
        font_id = QFontDatabase.addApplicationFont("C:/Windows/Fonts/meiryo.ttc")
        if font_id >= 0:
            self.addCleanup(QFontDatabase.removeApplicationFont, font_id)
            self.app.setFont(QFont("Meiryo UI", 9))
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.w = MainWindow(kifu_settings=QSettings(str(tmp / "settings.ini"), QSettings.IniFormat))
        self.w.show()
        self.w.activateWindow()
        self.game = self.w.controller
        self.match = self.game.match_controller
        self.group = self.w.board_display_group
        self.board = self.w.board_widget
        self.addCleanup(self.close)
        run_events_for(20)

    def close(self):
        self.w.close()
        self.assertTrue(wait_for_qt(lambda: not self.w.isVisible() and not self.game._engines, seconds=5))
        destroy_widgets(self.w, self.w.debug_window)

    def start(self, *, black_name="山田 太郎", **options):
        self.game.new_game_from_settings(dict(black_player="Human", white_player="Human",
                                              black_name=black_name, white_name="佐藤 花子", **options))
        run_events_for(10)

    def resize(self, width, height):
        self.w.resize(width, height)
        run_events_for(20)
        self.assertEqual(self.w.size().toTuple(), (width, height))

    def test_seats_follow_stands_with_long_names_and_per_side_clocks(self):
        self.start(black_name="先手の長い名前" * 40, time_mode="increment", black_main_time_min=5, white_main_time_min=7,
                   black_increment_ms=1500, white_increment_ms=3000)
        self.assertTrue(self.game.submit_human_move(move_from_usi("N*1f")))
        self.assertTrue(wait_for_qt(self.w.pause_button.isEnabled, seconds=2))
        self.w.pause_button.click()
        self.assertEqual(self.match.state, GameState.PAUSED)
        self.assertIn("一時停止", self.w.mode_label.text())
        black, white = self.group.seats.values()
        self.assertEqual((black.rule, white.rule), ("加算 +1.5秒", "加算 +3秒"))
        self.assertEqual((black.active, white.active), (False, True))
        self.assertIn("先手の長い名前" * 40, black.toolTip())
        self.assertEqual(white.name, "佐藤 花子")
        times = (black.clock, white.clock)
        for dark in (False, True):
            self.app.setPalette(analysis_palette(dark))
            for size in ((1100, 620), (640, 420), (830, 525), (1120, 720)):
                self.resize(*size)
                for flipped in (False, True):
                    self.w.flip_board_action.setChecked(flipped)
                    self.assertEqual(black.x() < white.x(), flipped)
                    for seat, stand in ((black, self.w.black_hand_stand), (white, self.w.white_hand_stand)):
                        self.assertEqual(seat.x(), stand.x())
                        self.assertEqual(seat.width(), stand.width())
                        self.assertFalse(seat.geometry().intersects(stand.geometry()))
                        self.assertTrue(self.group.rect().contains(seat.geometry()),
                                        (size, flipped, self.group.rect(), stand.geometry(), seat.geometry()))
                    self.assertEqual((black.clock, white.clock), times)
                    self.assertEqual((black.active, white.active), (False, True))
                    self.assertGreaterEqual(self.group.scale * 64, 42)
                    self.assertFalse(self.w.grab().isNull())

    def test_shared_commands_and_one_action_per_click(self):
        self.assertFalse(self.w.pause_button.isEnabled())
        self.assertFalse(self.w.undo_button.isEnabled())
        for button, action in ((self.w.match_button, self.w.match_action),
                               (self.w.pause_button, self.w.pause_match_action),
                               (self.w.undo_button, self.w.undo_action),
                               (self.w.flip_button, self.w.flip_board_action)):
            self.assertIs(button.defaultAction(), action)
        self.assertNotIn(self.w.match_action, self.w.menuBar().actions())
        self.assertIn(self.w.match_action, self.w.match_operations_menu.actions())
        self.assertEqual(self.w.match_action.text(), "新規対局…")
        self.assertEqual(self.w.match_button.text(), "新規対局…")
        with patch.object(self.w.match_setting_dialog, "exec", return_value=0) as dialog:
            self.w.match_button.click()
            dialog.assert_called_once()
            dialog.reset_mock()
            QTest.keyClick(self.w, Qt.Key_G, Qt.AltModifier)
            dialog.assert_called_once()
        self.start(time_mode="byoyomi", black_byoyomi_ms=5000, white_byoyomi_ms=10000)
        self.assertEqual([s.rule for s in self.group.seats.values()], ["秒読み 5秒", "秒読み 10秒"])
        self.assertTrue(self.game.submit_human_move(move_from_usi("N*1f")))
        self.assertTrue(self.w.undo_button.isEnabled())
        self.assertTrue(wait_for_qt(self.w.pause_button.isEnabled, seconds=2))
        self.w.pause_button.click()
        self.assertFalse(self.w.undo_action.isEnabled())
        self.assertFalse(self.w.resign_action.isEnabled())
        self.w.pause_match_action.trigger()
        self.assertTrue(self.w.resign_action.isEnabled())
        self.w.undo_button.click()
        self.assertEqual(len(self.game.position.move_history), 0)
        self.assertFalse(self.w.undo_button.isEnabled())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel) as confirm:
            self.w.resign_action.trigger()
            confirm.assert_called_once()
        self.assertFalse(self.match.is_ended())

    def test_keyboard_and_page_switch_keep_placement_selection(self):
        self.start(time_mode="none")
        self.resize(640, 420)
        self.w.flip_button.setFocus()
        QTest.keyClick(self.w.flip_button, Qt.Key_Tab)
        self.assertTrue(self.w.page_button.hasFocus())
        stand = self.w.black_hand_stand
        stand.setFocus()
        QTest.keyClick(stand, Qt.Key_Space)
        piece = stand.selected_piece
        self.assertIsNotNone(piece)
        targets = self.board._highlight_squares.copy()
        self.w.page_button.click()
        self.assertFalse(self.board.isVisible())
        self.assertTrue(self.w.move_list_widget.isVisible())
        self.w.page_button.click()
        self.assertEqual(stand.selected_piece, piece)
        self.assertEqual(self.board._highlight_squares, targets)
        self.board.setFocus()
        QTest.keyClick(self.board, Qt.Key_Escape)
        self.assertIsNone(stand.selected_piece)
        QTest.keyClick(stand, Qt.Key_Return)
        self.w.flip_button.click()
        self.board.setFocus()
        QTest.keyClick(self.board, Qt.Key_Left)
        self.assertEqual(self.board._cursor_square, "5f")
        QTest.keyClick(self.board, Qt.Key_Return)
        self.assertEqual(self.game.position.move_history, [move_from_usi(piece + "*5f")])
        self.assertTrue(self.group.seats["white"].active)

    def test_splitter_restores_dragged_height_after_gradual_resize(self):
        self.resize(1120, 790)
        self.start(time_mode="none", show_game_result=False)
        for token in MATE_HISTORY[:16]:
            self.assertTrue(self.game.submit_human_move(move_from_usi(token)))
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        self.assertTrue(self.w.request_current_replay())
        self.assertTrue(wait_for_qt(lambda: self.w._replay is not None, seconds=4))
        self.w.seek_replay(13)
        self.assertTrue(self.w.show_record_analysis())
        splitter = self.w.search_splitter
        handle = splitter.handle(1)
        run_events_for(20)
        center = handle.rect().center()
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
        QTest.mouseMove(handle, center + QPoint(0, -90))
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=center)
        height = splitter.sizes()[1]
        for size in ((980, 690), (840, 620), (640, 420), (840, 620), (980, 690), (1120, 790)):
            self.resize(*size)
            self.assertEqual(self.w._replay.ply, 13)
            self.assertEqual(self.w.record_analysis_panel.graph.selected, 13)
        self.assertAlmostEqual(splitter.sizes()[1], height, delta=2)

    def test_replay_switch_keeps_row_and_blocks_board_input(self):
        self.start(time_mode="none", show_game_result=False)
        for token in MATE_HISTORY[:16]:
            self.assertTrue(self.game.submit_human_move(move_from_usi(token)))
        self.assertIn("対局中", self.w.mode_label.text())
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        self.assertIn("終局", self.w.mode_label.text())
        self.assertTrue(self.w.request_current_replay())
        self.assertTrue(wait_for_qt(lambda: self.w._replay is not None, seconds=4))
        self.w.seek_replay(13)
        selected = self.w.replay_panel.move_list.currentItem()
        self.resize(640, 420)
        self.w.flip_button.click()
        self.w.page_button.click()
        self.assertIs(selected, self.w.replay_panel.move_list.currentItem())
        self.w.page_button.click()
        QTest.keyClick(self.board, Qt.Key_Return)
        self.assertFalse(self.board.input_enabled)
        self.assertEqual(self.w._replay.ply, 13)
        self.resize(1100, 620)
        self.assertIs(selected, self.w.replay_panel.move_list.currentItem())
        self.assertTrue(self.board.is_flipped())
        self.assertEqual(self.group.seats["black"].name, "山田 太郎")
        self.w.leave_replay()
        self.assertTrue(self.board.input_enabled)
        self.assertTrue(self.match.is_ended())
