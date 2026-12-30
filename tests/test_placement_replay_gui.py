from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_main_window, run_events_for, wait_for_qt
from source.controller.match_controller import EndReason
from source.gui.kifu_dialogs import SaveChoice
from source.gui.kifu_save_manager import AutoSaveState
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, PlacementOutputFormat, save_ki2
from source.kifu.model import RecordedEndReason, RecordState
from source.kifu.placement_file import load_placement_file
from test_move_list_widget import theme_palette
from test_placement_files import battle_capture, placement_capture
from test_placement_record import standard_moves


class PlacementReplayGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=self.settings)
        self.window.resize(1024, 620)
        self.window.show()
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.panel = self.window.replay_panel
        self.view = self.panel.move_list
        self.actions = self.window.file_actions
        self.addCleanup(self.close)

    def close(self):
        with (patch.object(self.actions.dialogs, "choose_exit", return_value="cancel"),
              patch.object(self.actions.dialogs, "confirm", return_value=True)):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.actions.saves.busy
                      and not self.window._replay_preparation.busy and not self.game._engines)
        destroy_main_window(self.window)

    def wait(self, condition):
        self.assertTrue(wait_for_qt(condition, seconds=8), "Qtの処理待ちが時間切れ")

    def place(self, moves):
        for move in moves:
            self.assertTrue(self.game.submit_human_move(move.to_move()))

    def open_file(self, name, plan_source, mode):
        path = self.root / name
        save_ki2(Ki2SavePlan(plan_source, path, mode))
        self.assertTrue(self.window.request_file_replay(path))
        self.wait(lambda: self.window.replay_source() is not None)
        return self.window._replay

    def click_row(self, row):
        item = self.view.item(row)
        self.view.scrollToItem(item)
        rect = self.view.visualItemRect(item)
        self.assertTrue(rect.intersects(self.view.viewport().rect()))
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())

    def row_for(self, ply):
        return next(row for row in range(self.view.count()) if self.view.replay_ply_at(row) == ply)

    def assert_frame(self, session, ply):
        self.assertEqual(session.ply, ply)
        self.assertEqual(self.view.replay_ply_at(self.view.currentRow()), ply)
        self.assertEqual(self.window.board_widget._board, session.frame.board_for_display())
        self.assertEqual(self.window.board_widget.last_move, session.last_move)
        hands = session.frame.hands_for_display()
        self.assertEqual(self.window.black_hand_stand.hands, hands["black"])
        self.assertEqual(self.window.white_hand_stand.hands, hands["white"])
        self.assertEqual(self.window.black_hand_stand.active, session.frame.side_to_move == "black")
        self.assertEqual(self.window.white_hand_stand.active, session.frame.side_to_move == "white")

    def test_all_frames_and_navigation_cross_two_nonselectable_headings(self):
        source = battle_capture(standard_moves("B", "R"), advance=True)
        session = self.open_file("ordered.ki2", source, Ki2OutputFormat.ENRICHED)
        self.assert_frame(session, 0)
        self.assertEqual(self.view.item(0).text(), "配置フェーズ")
        boundary_row = self.row_for(13) - 1
        self.assertEqual(self.view.item(boundary_row).text(), "対局フェーズ")
        self.assertIsNone(self.view.replay_ply_at(boundary_row))
        self.assertFalse(self.view.item(boundary_row).flags() & Qt.ItemFlag.ItemIsSelectable)
        self.assertEqual(self.view.item(self.row_for(13)).text(), "1. ▲６四歩")
        self.assertEqual(self.window.black_hand_stand.hands["K"], 1)
        self.assertIn("通算 0 / 13手", self.panel.turn_label.text())

        for ply in range(1, 14):
            self.panel.next_button.click()
            self.assert_frame(session, ply)
            if ply == 11:
                self.assertEqual(self.window.black_hand_stand.hands, {})
                self.assertEqual(self.window.white_hand_stand.hands, {"R": 1, "B": 1})
                self.assertIn("配置 11 / 12手", self.panel.turn_label.text())
            if ply == 12:
                self.assertIn("配置完了・対局0手", self.panel.turn_label.text())
                self.assertEqual(self.window.board_widget.last_move_squares, ("6a",))
                self.assertEqual(self.window.white_hand_stand.hands, {})
        self.assertIn("対局 1 / 1手", self.panel.turn_label.text())
        self.assertEqual(self.window.board_widget.last_move_squares, ("6e", "6d"))
        self.assertFalse(self.panel.next_button.isEnabled())
        for ply in range(12, -1, -1):
            self.panel.back_button.click()
            self.assert_frame(session, ply)
        self.assertFalse(self.panel.back_button.isEnabled())

        self.click_row(self.row_for(12))
        self.assert_frame(session, 12)
        self.click_row(boundary_row)
        self.assert_frame(session, 12)
        self.window.activateWindow()
        self.view.setFocus()
        QTest.keyClick(self.view, Qt.Key.Key_Right)
        self.assert_frame(session, 13)
        QTest.keyClick(self.view, Qt.Key.Key_Left)
        self.assert_frame(session, 12)
        QTest.keyClick(self.view, Qt.Key.Key_Down)
        self.assert_frame(session, 13)
        QTest.keyClick(self.view, Qt.Key.Key_Up)
        self.assert_frame(session, 12)
        self.panel.first_button.click()
        self.assert_frame(session, 0)
        self.panel.last_button.click()
        self.assert_frame(session, 13)

    def test_view_blocks_real_mouse_input_and_restores_live_board_and_clock(self):
        clock_before = self.match.match_clock
        position = self.game.position
        identity = self.game.replay_identity
        key = position.repetition_key()
        source = placement_capture(standard_moves("R", "B")[:11])
        session = self.open_file("partial.rrkifu", source, PlacementOutputFormat.JSON)
        board, stand = self.window.board_widget, self.window.black_hand_stand
        square_spy, hand_spy = QSignalSpy(board.square_clicked), QSignalSpy(stand.hand_piece_clicked)
        self.assertFalse(self.window.clock_timer.isActive())
        self.assertIsNotNone(stand.piece_layout("K"))
        king_point = stand._transform().map_rect(stand.piece_layout("K").slot).center().toPoint()
        QTest.mouseClick(stand, Qt.MouseButton.LeftButton, pos=king_point)
        QTest.mouseClick(board, Qt.MouseButton.LeftButton, pos=board.get_square_rect_f("6f").center().toPoint())
        self.assertEqual((square_spy.count(), hand_spy.count()), (0, 0))
        self.assertFalse(self.game.submit_human_move(standard_moves()[0].to_move()))
        self.panel.last_button.click()
        self.assert_frame(session, 11)
        self.assertEqual(self.game.replay_identity, identity)
        self.assertEqual(position.repetition_key(), key)
        self.assertFalse(position.move_history)
        self.assertIs(self.match.match_clock, clock_before)
        self.assertIsNone(self.match._active_search)
        self.panel.return_button.click()
        self.assertIsNone(self.window.replay_source())
        self.assertIs(self.game.position, position)
        self.assertEqual(self.window.board_widget._board, position.board)
        self.assertTrue(self.window.board_widget.input_enabled and stand.input_enabled)
        self.assertTrue(self.window.clock_timer.isActive())
        QTest.mouseClick(stand, Qt.MouseButton.LeftButton, pos=king_point)
        QTest.mouseClick(board, Qt.MouseButton.LeftButton, pos=board.get_square_rect_f("6f").center().toPoint())
        self.assertEqual((square_spy.count(), hand_spy.count()), (1, 1))
        self.assertEqual(len(position.move_history), 1)

    def test_partial_ended_popup_and_interruption_use_final_confirmed_placement(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.game.new_game_from_settings({"time_mode": "byoyomi", "byoyomi_ms": 5000})
                moves = standard_moves()
                self.place(moves[:4])
                self.game.undo_move()
                snapshot = self.game.capture_match_record()
                elapsed = self.game.match_clock.snapshot_remaining()
                if interrupted:
                    self.game.interrupt_match()
                    self.wait(self.window.game_result_action.isEnabled)
                    self.window.game_result_action.trigger()
                else:
                    self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
                self.wait(lambda: self.window._game_result_dialog is not None and self.window._game_result_dialog.isVisible())
                dialog = self.window._game_result_dialog
                self.assertTrue(dialog.replay_button.isEnabled())
                dialog.replay_button.click()
                self.wait(lambda: self.window._replay is not None)
                session = self.window._replay
                self.assert_frame(session, 3)
                self.assertEqual(session.prepared.record.placement, snapshot.record.placement)
                self.assertIsNone(session.frame.board_for_display()["2a"])
                self.assertEqual(session.prepared.record.result.reason,
                                 RecordedEndReason.INTERRUPTED if interrupted else RecordedEndReason.RESIGNATION)
                self.panel.first_button.click()
                self.assert_frame(session, 0)
                self.panel.return_button.click()
                self.assertEqual(self.game.match_clock.snapshot_remaining(), elapsed)
                self.assertEqual(self.game.position.move_history, [move.to_move() for move in moves[:3]])
                self.assertIs(self.match.result.reason, EndReason.INTERRUPTED if interrupted else EndReason.RESIGNATION)

    def test_save_from_either_phase_uses_original_complete_record(self):
        captured = battle_capture(standard_moves(), advance=True)
        session = self.open_file("complete.ki2", captured, Ki2OutputFormat.ENRICHED)
        for ply in (2, 12, 13):
            with self.subTest(ply=ply):
                self.window.seek_replay(ply)
                target = self.root / f"copy-{ply}.ki2"
                with patch.object(self.actions.dialogs, "choose_save",
                                  return_value=SaveChoice(str(target), Ki2OutputFormat.ENRICHED)):
                    self.assertTrue(self.actions.save())
                self.wait(lambda: self.actions.saving is None and target.exists())
                self.assertEqual(load_ki2(target).record, captured.record)
                self.assert_frame(session, ply)

    def test_flip_resize_and_theme_preserve_rows_and_frame(self):
        captured = battle_capture(standard_moves(), advance=True)
        session = self.open_file("complete.ki2", captured, Ki2OutputFormat.ENRICHED)
        self.window.seek_replay(11)
        before = session.frame
        old_geometry = self.window.board_widget.geometry()
        for dark in (True, False):
            with self.subTest(dark=dark):
                palette = theme_palette(dark=dark)
                self.window.setPalette(palette)
                self.window.flip_board_action.setChecked(dark)
                self.window.resize(850 if dark else 1100, 410 if dark else 650)
                run_events_for(10)
                self.assert_frame(session, 11)
                self.assertIs(session.frame, before)
                self.assertEqual(self.view.palette().color(QPalette.ColorRole.Base), palette.color(QPalette.ColorRole.Base))
                self.assertEqual(self.window.board_widget.is_flipped(), dark)
                self.assertNotEqual(self.window.board_widget.geometry(), old_geometry)
                rect = self.view.visualItemRect(self.view.currentItem())
                self.assertTrue(self.view.viewport().rect().intersects(rect))

    def test_basic_exclusion_and_missing_omission_approval_are_visible(self):
        old = AutosaveSettings(True, self.root, Ki2OutputFormat.BASIC, True, 1)
        self.game.new_game_from_settings({"autosave": old})
        self.game.interrupt_match()
        self.wait(self.window.game_result_action.isEnabled)
        self.window.game_result_action.trigger()
        self.wait(lambda: self.window._game_result_dialog is not None and self.window._game_result_dialog.isVisible())
        popup = self.window._game_result_dialog
        self.assertIn("基本KI2は配置完了局のみ", popup.autosave_label.text())
        self.assertEqual(self.actions.saves.accepted, 0)
        self.assertFalse(list(self.root.glob("*.rrkifu")))
        self.game.new_game_from_settings({"autosave": replace(old, interrupted=False)})
        self.place(standard_moves())
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        key = self.game.game_result.key
        self.wait(lambda: self.actions.saves.auto_state(key) is AutoSaveState.FAILED
                  and popup.isVisible() and "保存失敗" in popup.autosave_label.text())
        popup.autosave_details_button.click()
        details = self.window._autosave_details
        self.assertIn("配置手順の省略が承認されていません", details.text.toPlainText())
        self.assertFalse(list(self.root.glob("*.ki2")))
        self.assertIs(self.game.game_result.result.reason, EndReason.RESIGNATION)
        self.assertIs(self.game.capture_match_record().record.result.state, RecordState.FINISHED)
