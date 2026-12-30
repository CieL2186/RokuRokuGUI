from functools import partial
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import PropertyMock, patch

from PySide6.QtCore import QEvent, QPoint, QRect, QSettings, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette
from PySide6.QtWidgets import QApplication, QMessageBox

from qt_test_support import destroy_main_window
from source.controller.match_controller import EndReason, GameState
from source.core.move import Move
from source.debug_log import LogKind
from source.engine.ai_worker import AIWorker
from source.gui.kifu_dialogs import SaveChoice
from source.gui.kifu_save_manager import AUTOSAVE_LIMIT
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, save_ki2
from source.kifu.model import ClockSampleKind, RecordState
from test_ai_move_pacing import ManualTimer
from test_engine_communication import FIXTURE, PYTHON
from test_ki2_reader import standard_document
from test_repetition import position_for


class PauseResumeGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = TemporaryDirectory(prefix="roku-pause-gui-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=settings)
        self.addCleanup(destroy_main_window, self.window)
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.files = self.window.file_actions
        self.pause = self.window.pause_match_action
        self.addCleanup(self.close_window)
        self.window.show()
        self.app.processEvents()

    def wait(self, condition):
        deadline = time.monotonic() + 6
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.002)
        self.app.processEvents()
        self.assertTrue(condition(), "Qt の処理待ちが時間切れ")

    def close_window(self):
        with patch.object(self.files.dialogs, "choose_exit", return_value="cancel"):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.game._engines and not self.files.saves.busy
                      and not self.window.debug_window.export_busy and not self.window._replay_preparation.busy)

    def start_ai(self, black, *, white=None, position=None, release=None, **extra):
        def factory(side, **kwargs):
            mode = black if side == "black" else white
            arguments = ("-u", str(FIXTURE), mode)
            if release is not None:
                arguments += (str(release),)
            return AIWorker(side, **kwargs, arguments=arguments)

        settings = {"black_player": "AI", "black_engine_path": PYTHON,
                    "white_player": "Human" if white is None else "AI", "white_engine_path": PYTHON, **extra}
        with patch("source.controller.game_controller.AIWorker", factory):
            self.game._request_new_game(settings, position)

    def rows(self):
        window = self.window.debug_window
        while window.inbox.stats()[0]:
            window._drain()
        window._render(force=True)
        return list(window.journal.entries())

    def wait_for_go(self):
        self.wait(lambda: any(row.kind is LogKind.GO and row.context.match_id == self.match.match_id
                              for row in self.rows()))

    def gate(self):
        release = self.root / "release"
        self.addCleanup(release.touch)
        return release

    def grab(self, widget, name):
        folder = os.environ.get("ROKU_PAUSE_SCREENSHOTS")
        if folder:
            if widget is self.window:
                self.window._update_clock_label()
            self.app.processEvents()
            self.assertTrue(widget.grab().save(str(Path(folder) / f"{name}.png")))

    def test_placement_pause_resume_actions_and_menu_keep_the_same_clock_and_board(self):
        w = self.window
        self.assertFalse(self.pause.isEnabled())
        self.game.new_game_from_settings({"time_mode": "byoyomi", "byoyomi_ms": 5000})
        self.wait(self.pause.isEnabled)
        self.assertEqual(self.pause.text(), "一時停止")
        self.assertEqual(w.menuBar().actions()[2], self.pause)
        self.assertEqual(w.interrupt_match_action.text(), "対局を中断して終了")
        self.assertIn(w.interrupt_match_action, w.match_operations_menu.actions())
        self.grab(w, "01-pause-action")
        if os.environ.get("ROKU_PAUSE_SCREENSHOTS"):
            menu = w.match_operations_menu
            anchor = w.menuBar().actionGeometry(menu.menuAction()).bottomLeft()
            menu.popup(w.menuBar().mapToGlobal(anchor + QPoint(0, 1)))
            self.grab(menu, "04-match-operations")
            menu.hide()
        self.game.select_hand_piece("black", "K")
        before = self.match.position.repetition_key()
        turn_id = self.match.turn_id
        self.pause.trigger()
        self.assertEqual((self.match.state, self.pause.text()), (GameState.PAUSED, "対局再開"))
        self.assertTrue(self.pause.isEnabled())
        self.assertIn("一時停止", w.status_label.text())
        self.assertFalse(w.undo_button.isEnabled() or w.resign_action.isEnabled() or w.open_kifu_action.isEnabled()
                         or w.replay_match_action.isEnabled())
        self.assertTrue(w.save_kifu_action.isEnabled())
        self.assertTrue(w.flip_board_action.isEnabled() and w.debug_action.isEnabled())
        self.assertFalse(self.game.black_player.has_selection)
        w.flip_board_action.trigger()
        w.resize(w.width() + 30, w.height() + 20)
        self.assertTrue(w.flip_board_action.isChecked())
        frozen = self.game.match_clock.elapsed_ms()
        w._update_clock_label()
        self.assertEqual((self.game.match_clock.elapsed_ms(), self.match.position.repetition_key()), (frozen, before))
        self.pause.trigger()
        self.assertEqual((self.match.state, self.match.turn_id), (GameState.WAIT_HUMAN, turn_id))
        self.assertTrue(w.resign_action.isEnabled())
        self.game.select_hand_piece("black", "K")
        self.game.handle_square_clicked("6f")
        self.assertEqual(self.match.position.move_history, [Move(None, "6f", drop_piece="K")])

    def test_battle_promotion_panel_is_cleared_and_the_move_can_be_selected_again(self):
        self.game._request_new_game({}, position_for({"6f": "K", "1a": "k", "2c": "P"}))
        self.wait(self.pause.isEnabled)
        for square in ("2c", "2b"):
            self.game.handle_square_clicked(square)
        self.assertTrue(self.window.promotion_widget.isVisible())
        self.pause.trigger()
        self.assertFalse(self.window.promotion_widget.isVisible())
        self.assertFalse(self.game.black_player.has_selection)
        self.assertEqual(self.match.position.move_history, [])
        self.pause.trigger()
        for square in ("2c", "2b"):
            self.game.handle_square_clicked(square)
        self.window.promote_button.click()
        self.assertEqual(self.match.position.move_history, [Move("2c", "2b", promote=True)])

    def test_pause_completes_inside_settings_dialog_and_cancel_keeps_ai_vs_ai_paused(self):
        gate = self.gate()
        self.start_ai("gated_stop", white="hold", release=gate)
        self.wait_for_go()
        self.pause.trigger()
        self.assertEqual((self.match.state, self.pause.text()), (GameState.PAUSING, "停止処理中…"))
        self.assertFalse(self.pause.isEnabled())
        self.assertIn("停止処理中", self.window.status_label.text())
        self.grab(self.window, "02-stopping")
        self.pause.trigger()
        self.assertIs(self.match.state, GameState.PAUSING)

        def cancel_after_engine_ack():
            gate.touch()
            self.wait(lambda: self.match.state is GameState.PAUSED)
            self.assertEqual(self.pause.text(), "対局再開")
            self.assertFalse(self.pause.isEnabled())
            return 0

        with patch.object(self.window.match_setting_dialog, "exec", side_effect=cancel_after_engine_ack):
            self.window.match_action.trigger()
        self.assertTrue(self.pause.isEnabled())
        self.assertEqual(self.match.position.move_history, [])
        self.grab(self.window, "03-resume-action")
        self.pause.trigger()
        self.wait(lambda: len(self.match.position.move_history) == 1)
        self.assertEqual(self.match.current_side(), "white")
        kinds = {row.kind for row in self.rows() if row.context.match_id == self.match.match_id}
        self.assertTrue({LogKind.PAUSE_REQUESTED, LogKind.SEARCH_CANCELLED_FOR_PAUSE, LogKind.PAUSE_COMPLETED,
                         LogKind.RESUME_REQUESTED, LogKind.RESUME_COMPLETED, LogKind.SEARCH_RESTARTED} <= kinds)
        self.window.debug_action.trigger()
        debug = self.window.debug_window
        debug.phase_combo.setCurrentIndex(debug.phase_combo.findData("配置"))
        debug.jump.click()
        attempts = debug.first_pane.search_combo
        self.assertEqual(attempts.count(), 3)
        attempts.setCurrentIndex(1)
        self.assertIn("一時停止による取消", debug.first_pane.editor.toPlainText())
        self.grab(debug, "05-log-cancelled-search")
        attempts.setCurrentIndex(2)
        self.assertIn("再開後の探索", debug.first_pane.editor.toPlainText())
        self.grab(debug, "06-log-restarted-search")

    def test_new_match_accepted_while_stopping_ignores_old_engine_events(self):
        gate = self.gate()
        self.start_ai("gated_stop", release=gate)
        self.wait_for_go()
        player = self.game.black_player
        old_id = self.match.match_id
        self.pause.trigger()
        stop = self.match.stopping_search
        self.assertIsNotNone(stop)
        dialog = self.window.match_setting_dialog
        with patch.object(dialog, "exec", return_value=1), patch.object(dialog, "get_settings", return_value={}):
            self.window.match_action.trigger()
        self.assertFalse(self.pause.isEnabled())
        self.assertEqual(self.match.match_id, old_id)
        gate.touch()
        self.wait(lambda: self.match.match_id != old_id and self.pause.isEnabled())
        self.assertFalse(player.is_busy)
        self.game._on_engine_pause_completed(player, stop)
        self.game._on_engine_failure(player, stop.request, "旧局")
        self.assertEqual((self.match.state, self.pause.text()), (GameState.WAIT_HUMAN, "一時停止"))
        self.assertIsNone(self.window._game_result_dialog)

    def test_stop_failure_shows_actual_result_and_enables_a_fresh_game(self):
        self.start_ai("exit_on_stop")
        self.wait_for_go()
        player = self.game.black_player
        self.pause.trigger()
        self.wait(lambda: self.window._game_result_dialog is not None and self.window._game_result_dialog.isVisible())
        self.wait(lambda: not player.is_busy)
        self.assertIs(self.match.result.reason, EndReason.ENGINE_ERROR)
        self.assertFalse(self.pause.isEnabled())
        kinds = {row.kind for row in self.rows()}
        self.assertTrue({LogKind.PAUSE_FAILED, LogKind.ERROR, LogKind.MATCH_END} <= kinds)
        self.assertNotIn(LogKind.PAUSE_COMPLETED, kinds)
        dialog = self.window.match_setting_dialog
        with patch.object(dialog, "exec", return_value=1), patch.object(dialog, "get_settings", return_value={}):
            self.window.match_action.trigger()
        self.wait(self.pause.isEnabled)
        self.assertEqual(self.pause.text(), "一時停止")

    def test_preparation_disables_pause_and_close_while_stopping_reaps_engine(self):
        gate = self.gate()
        self.start_ai("gated_stop", release=gate)
        self.assertIs(self.match.state, GameState.PREPARING)
        self.assertFalse(self.pause.isEnabled())
        self.wait_for_go()
        player = self.game.black_player
        self.pause.trigger()
        self.assertIs(self.match.state, GameState.PAUSING)
        self.window.close()
        gate.touch()
        self.wait(lambda: not player.is_busy and not self.window.isVisible())
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
        self.assertIsNone(self.match.stopping_search)

    def test_replay_disables_pause_and_terminal_undo_recovers_normal_actions(self):
        position = parse_ki2(standard_document()).record.initial_position.to_position()
        self.game._request_new_game({}, position)
        self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        self.wait(lambda: self.window.game_result_action.isEnabled())
        self.assertFalse(self.pause.isEnabled())
        self.assertTrue(self.window.request_current_replay())
        self.wait(lambda: self.window.replay_source() is not None)
        self.assertFalse(self.pause.isEnabled())
        self.window.leave_replay()
        self.window.undo_button.click()
        self.wait(self.pause.isEnabled)
        self.assertEqual((self.match.state, self.pause.text()), (GameState.WAIT_HUMAN, "一時停止"))

    def test_close_and_capacity_confirmation_cancel_keep_the_match_paused(self):
        position = parse_ki2(standard_document()).record.initial_position.to_position()
        autosave = AutosaveSettings(True, self.root, interrupted=True)
        self.game._request_new_game({"autosave": autosave}, position)
        self.wait(self.pause.isEnabled)
        self.pause.trigger()
        old_id = self.match.match_id
        with patch.object(self.files.dialogs, "choose_exit", return_value="back") as confirm_exit:
            self.assertFalse(self.window.close())
            confirm_exit.assert_called_once()
        dialog = self.window.match_setting_dialog
        with (patch.object(dialog, "exec", return_value=1), patch.object(dialog, "get_settings", return_value={}),
              patch.object(type(self.files.saves), "normal_count", new_callable=PropertyMock, return_value=AUTOSAVE_LIMIT),
              patch.object(self.files.dialogs, "confirm", return_value=False) as capacity):
            self.window.match_action.trigger()
            capacity.assert_called_once()
        self.assertEqual((self.match.match_id, self.match.state), (old_id, GameState.PAUSED))
        self.assertTrue(self.pause.isEnabled())
        self.assertFalse(list(self.root.glob("*.ki2")))

    def test_manual_save_while_paused_freezes_pending_ai_move_and_normal_end_autosaves(self):
        timer = ManualTimer()
        now = [0.0]
        self.match._now = lambda: now[0]
        self.match._schedule_ai_move = timer.arm
        position = parse_ki2(standard_document()).record.initial_position.to_position()
        automatic = self.root / "automatic"
        automatic.mkdir()
        self.start_ai("battle_first_move", position=position, time_mode="increment", main_time_min=1,
                      increment_ms=500, ai_move_min_ms=3000, autosave=AutosaveSettings(True, automatic))
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
        old_timer = timer.active
        self.pause.trigger()
        self.assertTrue(self.window.save_kifu_action.isEnabled())
        self.assertIsNone(self.window._game_result_dialog)
        self.assertFalse(list(automatic.glob("*.ki2")))
        destination = self.root / "manual.ki2"
        entered, release = Event(), Event()
        self.addCleanup(release.set)

        def gate_save(plan, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("保存処理の解放待ち")
            return save_ki2(plan, **kwargs)

        with (patch("source.gui.kifu_save_worker.save_ki2", side_effect=gate_save),
              patch.object(self.files.dialogs, "choose_save",
                           return_value=SaveChoice(str(destination), Ki2OutputFormat.ENRICHED))):
            self.window.save_kifu_action.trigger()
            self.wait(entered.is_set)
            self.pause.trigger()
            self.assertIs(self.match.state, GameState.WAIT_AI_MOVE)
            self.pause.trigger()
            self.assertIs(self.match.state, GameState.PAUSED)
            self.pause.trigger()
            now[0] = 3.0
            old_timer()
            self.assertFalse(position.move_history)
            timer.active()
            self.assertEqual(position.move_history, [Move("6e", "6d")])
            release.set()
            self.wait(lambda: self.files.saving is None and destination.is_file())
        record = load_ki2(destination).record
        self.assertEqual(record.plies, 0)
        self.assertIs(record.result.state, RecordState.IN_PROGRESS)
        snapshot = record.metadata.clock_snapshot
        self.assertIs(snapshot.kind, ClockSampleKind.SAVE)
        self.assertEqual((snapshot.committed.black_ms, snapshot.visible_remaining_ms), (60_000, 60_500))
        self.assertIsNone(self.window._game_result_dialog)
        with patch("source.gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            self.window.resign_action.trigger()
        self.wait(lambda: self.window._game_result_dialog is not None and not self.files.saves.busy)
        saved, = automatic.glob("*.ki2")
        self.assertEqual(load_ki2(saved).record.plies, 1)
        self.assertIs(self.match.result.reason, EndReason.RESIGNATION)
        kinds = {row.kind for row in self.rows()}
        self.assertTrue({LogKind.AI_WAIT_PAUSED, LogKind.AI_WAIT_RESUMED, LogKind.MATCH_END} <= kinds)

    def test_manual_save_is_available_in_battle_while_the_engine_is_stopping(self):
        gate = self.gate()
        position = parse_ki2(standard_document()).record.initial_position.to_position()
        self.start_ai("gated_stop", position=position, release=gate, time_mode="byoyomi", byoyomi_ms=4000)
        self.wait_for_go()
        self.pause.trigger()
        self.assertIs(self.match.state, GameState.PAUSING)
        self.assertTrue(self.window.save_kifu_action.isEnabled())
        frozen = self.game.match_clock.visible_remaining_ms("black")
        destination = self.root / "stopping.ki2"
        with patch.object(self.files.dialogs, "choose_save",
                          return_value=SaveChoice(str(destination), Ki2OutputFormat.ENRICHED)):
            self.window.save_kifu_action.trigger()
        gate.touch()
        self.wait(lambda: self.match.state is GameState.PAUSED and self.files.saving is None)
        record = load_ki2(destination).record
        self.assertEqual(record.plies, 0)
        self.assertIs(record.result.state, RecordState.IN_PROGRESS)
        self.assertEqual(record.metadata.clock_snapshot.visible_remaining_ms, frozen)

    def test_manual_interruption_menu_uses_the_preexisting_autosave_option(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                folder = self.root / str(enabled)
                folder.mkdir()
                position = parse_ki2(standard_document()).record.initial_position.to_position()
                self.game._request_new_game({"autosave": AutosaveSettings(True, folder, interrupted=enabled)}, position)
                self.wait(self.pause.isEnabled)
                self.pause.trigger()
                self.assertFalse(list(folder.glob("*.ki2")))
                self.window.interrupt_match_action.trigger()
                self.wait(lambda: not self.files.saves.busy)
                self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
                self.assertFalse(self.pause.isEnabled())
                self.assertIsNone(self.window._game_result_dialog)
                self.assertEqual(len(list(folder.glob("*.ki2"))), int(enabled))

    def test_recording_off_does_not_change_pause_resume_or_engine_cleanup(self):
        self.window.debug_window.clear()
        self.window.debug_window.set_recording(False)
        self.start_ai("hold")
        self.wait(lambda: self.match.state is GameState.WAIT_AI)
        self.pause.trigger()
        self.wait(lambda: self.match.state is GameState.PAUSED)
        self.pause.trigger()
        self.assertIs(self.match.state, GameState.WAIT_AI)
        self.assertEqual(self.rows(), [])
        self.window.interrupt_match_action.trigger()
        self.wait(lambda: not self.game._engines)
        self.assertEqual(self.rows(), [])

    def test_menu_geometry_with_light_and_dark_palettes(self):
        w = self.window
        self.game.new_game_from_settings({})
        self.wait(self.pause.isEnabled)
        font = self.app.font()
        application_font = QFontDatabase.addApplicationFont(str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/meiryo.ttc"))
        self.addCleanup(self.app.setFont, font)
        if application_font >= 0:
            self.addCleanup(QFontDatabase.removeApplicationFont, application_font)
            self.app.setFont(QFont("Meiryo UI", 9))
        palette = w.palette()
        dark = QPalette(palette)
        for role, color in ((QPalette.ColorRole.Window, "#252525"), (QPalette.ColorRole.WindowText, "#eeeeee"),
                            (QPalette.ColorRole.Base, "#161616"), (QPalette.ColorRole.Text, "#eeeeee"),
                            (QPalette.ColorRole.Button, "#303030"), (QPalette.ColorRole.ButtonText, "#eeeeee")):
            dark.setColor(role, QColor(color))
        if scale := os.environ.get("QT_SCALE_FACTOR"):
            self.assertAlmostEqual(w.devicePixelRatioF(), float(scale))
        for current in (palette, dark):
            w.setPalette(current)
            w.resize(w.minimumSizeHint())
            for state, label, status in (
                (GameState.WAIT_HUMAN, "一時停止", "先手の手番です。"),
                (GameState.PAUSING, "停止処理中…", "AIの停止処理中です。"),
                (GameState.PAUSED, "対局再開", "対局を一時停止しました。"),
            ):
                with self.subTest(label=label, window=current.color(QPalette.ColorRole.Window).name()):
                    with patch.object(self.match, "state", state):
                        w._set_status(status)
                        self.app.processEvents()
                        # Font changes can post a new layout request during processEvents().
                        # Measure the menu after the window has applied that request.
                        self.app.sendPostedEvents(w, QEvent.Type.LayoutRequest)
                        self.assertEqual(self.pause.text(), label)
                        menu = w.menuBar()
                        rect = menu.actionGeometry(self.pause)
                        self.assertTrue(menu.rect().contains(rect))
                        self.assertGreaterEqual(rect.width(), menu.fontMetrics().horizontalAdvance(label))
                        operations = w.match_operations_menu
                        operations.ensurePolished()
                        rect = operations.actionGeometry(w.interrupt_match_action)
                        self.assertGreaterEqual(rect.width(), operations.fontMetrics().horizontalAdvance(
                            w.interrupt_match_action.text()))
                        status_rect = w.status_label.fontMetrics().boundingRect(
                            QRect(0, 0, w.status_label.width(), w.status_label.height()),
                            Qt.TextFlag.TextWordWrap, w.status_label.text(),
                        )
                        self.assertLessEqual(status_rect.height(), w.status_label.height())
