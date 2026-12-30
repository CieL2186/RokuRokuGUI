from functools import partial
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from qt_test_support import destroy_main_window, destroy_widgets, run_events_for, wait_for_qt
from source.controller.end_settings import Adjudication
from source.controller.game_result import GameResult, InterruptionOrigin
from source.controller.match_controller import EndReason, GameState, MatchOutcome, MatchResult
from source.core.impasse import ImpasseDecision, ImpassePoints
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.engine.usi_parser import move_from_usi
from source.gui.game_result_dialog import GameResultDialog
from source.gui.main_window import MainWindow
from source.gui import kifu_save_worker
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2, parse_ki2
from test_ai_move_pacing import ManualTimer
from test_impasse import contested_position
from test_ki2_reader import standard_document


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/usi_engine.py"


def make_result(result, *, black="山田", white="模擬AI", complete=True, setup=12, battle=32, undo=2):
    return GameResult(2, 2, result, black, white, "対局" if complete else "配置", setup, battle, complete, undo, None)


class GameResultDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.dialog = GameResultDialog()
        self.addCleanup(destroy_widgets, self.dialog)
        self.addCleanup(self.dialog.close)

    def test_all_end_reasons_distinguish_winner_draw_and_no_outcome(self):
        white = MatchOutcome.WHITE_WIN
        none = MatchOutcome.NO_OUTCOME
        cases = {
            EndReason.CHECKMATE: (white, "後手の勝ち", "詰み"),
            EndReason.RESIGNATION: (white, "後手の勝ち", "投了（先手）"),
            EndReason.TIMEOUT: (white, "後手の勝ち", "時間切れ（先手）"),
            EndReason.ILLEGAL_MOVE: (white, "後手の勝ち", "不正着手・反則負け"),
            EndReason.REPETITION: (MatchOutcome.DRAW, "引き分け", "千日手"),
            EndReason.PERPETUAL_CHECK: (white, "後手の勝ち", "連続王手の千日手・反則負け"),
            EndReason.MUTUAL_PERPETUAL_CHECK: (none, "勝敗なし", "双方が連続王手のため裁定不能"),
            EndReason.MUTUAL_ENTRY: (white, "後手の勝ち", "相入玉"),
            EndReason.NO_LEGAL_MOVE: (none, "勝敗なし", "合法手がなく裁定不能"),
            EndReason.ENGINE_ERROR: (none, "エンジン異常で終了", "エンジン異常（先手）"),
            EndReason.INTERNAL_ERROR: (none, "内部処理エラーで終了", "内部処理エラー（先手）"),
            EndReason.INTERRUPTED: (none, "対局中断", "対局中断"),
        }
        self.assertEqual(set(cases), set(EndReason))
        for reason, (outcome, heading, detail) in cases.items():
            with self.subTest(reason=reason):
                self.dialog.set_game_result(make_result(MatchResult(outcome, reason, "black")))
                self.assertEqual(self.dialog.outcome_label.text(), heading)
                text = self.dialog.details.toPlainText()
                self.assertIn(detail, text)
                self.assertIn("先手  山田\n後手  模擬AI", text)
                self.assertIn("通常対局32手／配置12手", text)

    def test_placement_counts_and_adjudication_details(self):
        self.dialog.set_game_result(make_result(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.INTERRUPTED),
                                                complete=False, setup=11, battle=0))
        text = self.dialog.details.toPlainText()
        self.assertIn("配置11手（未完了）", text)
        self.assertNotIn("通常対局", text)

        decision = ImpasseDecision(14, points=ImpassePoints(13, 14), loser="black")
        result = MatchResult(MatchOutcome.WHITE_WIN, EndReason.MUTUAL_ENTRY, "black",
                             impasse=decision, adjudication=Adjudication.IMPASSE)
        self.dialog.set_game_result(make_result(result, battle=0, undo=1))
        self.assertEqual(self.dialog.outcome_label.text(), "後手の勝ち")
        text = self.dialog.details.toPlainText()
        self.assertIn("通常対局0手／配置12手", text)
        self.assertIn("先手13点／後手14点（基準14点）", text)
        self.assertEqual(self.dialog.undo_button.text(), "1手戻して再開")

        invalid = ImpasseDecision(14, invalid_reason="検証用の裁定不能")
        self.dialog.set_game_result(make_result(MatchResult(MatchOutcome.NO_OUTCOME, EndReason.REPETITION,
                                                            impasse=invalid)))
        self.assertEqual(self.dialog.outcome_label.text(), "勝敗なし")
        self.assertIn("持将棋の裁定不能  検証用の裁定不能", self.dialog.details.toPlainText())

    def test_wraps_plain_text_and_buttons_fit_under_light_and_dark_palettes(self):
        name = "<b>" + "長い対局者名" * 45 + "</b>"
        error = "<img src='invalid'>" + "diagnostic_without_spaces" * 70
        self.dialog.set_game_result(make_result(
            MatchResult(MatchOutcome.NO_OUTCOME, EndReason.ENGINE_ERROR, "black", error), black=name,
        ))
        for dark in (False, True):
            with self.subTest(dark=dark):
                palette = QPalette(self.app.palette())
                palette.setColor(QPalette.ColorRole.Window, QColor("#27292c" if dark else "#f5f5f5"))
                palette.setColor(QPalette.ColorRole.Base, QColor("#1b1d20" if dark else "#ffffff"))
                text_color = QColor("#efefef" if dark else "#151515")
                palette.setColor(QPalette.ColorRole.WindowText, text_color)
                palette.setColor(QPalette.ColorRole.Text, text_color)
                self.dialog.setPalette(palette)
                self.dialog.resize(295, 230)
                self.dialog.show()
                self.app.processEvents()
                self.assertEqual(self.dialog.outcome_label.palette().color(QPalette.ColorRole.WindowText), text_color)
                self.assertEqual(self.dialog.details.palette().color(QPalette.ColorRole.Text), text_color)
                text = self.dialog.details.toPlainText()
                self.assertIn(name, text)
                self.assertIn(error, text)
                self.assertEqual(self.dialog.details.horizontalScrollBar().maximum(), 0)
                self.assertGreater(self.dialog.details.verticalScrollBar().maximum(), 0)
                for button in (self.dialog.replay_button, self.dialog.undo_button,
                               self.dialog.new_game_button, self.dialog.close_button):
                    self.assertGreaterEqual(button.width(), button.sizeHint().width())
                    self.assertTrue(self.dialog.rect().contains(button.geometry()))

    def test_only_close_is_enabled_and_tab_and_return_can_close(self):
        self.dialog.show()
        self.dialog.details.setFocus()
        self.app.processEvents()
        self.assertFalse(any(button.isEnabled() for button in (self.dialog.replay_button, self.dialog.undo_button,
                                                               self.dialog.new_game_button)))
        QTest.keyClick(self.dialog.details, Qt.Key.Key_Tab)
        self.assertTrue(self.dialog.close_button.hasFocus())
        QTest.keyClick(self.dialog.close_button, Qt.Key.Key_Return)
        self.assertFalse(self.dialog.isVisible())


class GameResultGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory(prefix="roku-result-tests-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        prefs = QSettings(str(self.root / "prefs.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=prefs)
        self.addCleanup(destroy_main_window, self.window)
        self.window.show()
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.saves = self.window.file_actions.saves
        self.addCleanup(self.close)

    def wait(self, predicate, seconds=6):
        self.assertTrue(wait_for_qt(predicate, seconds=seconds), "Qtの処理待ちが時間切れ")

    def close(self):
        with patch.object(self.window.file_actions.dialogs, "choose_exit", return_value="wait"):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.saves.busy and not self.game._engines)
        self.assertIsNone(self.window._game_result_dialog)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def begin(self, settings=None, position=None):
        self.game._request_new_game(settings or {}, position)

    def resign(self):
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))

    def dialog_visible(self):
        dialog = self.window._game_result_dialog
        return dialog is not None and dialog.isVisible()

    def use_engine(self, mode, **timeouts):
        factory = partial(AIWorker, arguments=("-u", str(FIXTURE), mode), timeouts=EngineTimeouts(**timeouts))
        return patch("source.controller.game_controller.AIWorker", factory)

    def test_auto_display_runs_after_capture_and_with_autosave_off(self):
        self.begin({"black_name": "先手<em>", "white_name": "後手"})
        self.resign()
        result = self.game.game_result
        self.assertEqual((result.black_name, result.white_name), ("先手<em>", "後手"))
        self.assertIs(result.result, self.match.result)
        self.assertEqual((result.phase, result.placement_plies, result.battle_plies), ("配置", 0, 0))
        self.assertFalse(result.placement_complete)
        self.assertIsNone(self.game._terminal_capture)
        self.assertIsNone(self.window._game_result_dialog)

        original = self.window._present_game_result
        observations = []

        def observe(data, display):
            observations.append((self.match.capture_busy, self.match.state))
            original(data, display)

        with patch.object(self.window, "_present_game_result", side_effect=observe):
            self.wait(self.dialog_visible)
        self.assertEqual(observations, [(False, GameState.ENDED)])
        self.assertEqual(self.window._game_result_dialog.outcome_label.text(), "後手の勝ち")

    def test_close_escape_and_window_close_preserve_result_and_allow_manual_reopening(self):
        self.begin()
        self.resign()
        result = self.game.game_result
        self.wait(self.dialog_visible)
        dialog = self.window._game_result_dialog
        self.assertFalse(dialog.isModal())
        self.assertTrue(self.window.isEnabled())
        before = (self.match.match_id, self.match.position.repetition_key(), self.match.position.get_move_history(),
                  self.match.match_clock.snapshot_remaining(), self.saves.accepted)
        self.window.flip_board_action.trigger()
        self.assertTrue(self.window.flip_board_action.isChecked())
        actions = (dialog.close_button.click, lambda: QTest.keyClick(dialog, Qt.Key.Key_Escape), dialog.close)
        for close_dialog in actions:
            close_dialog()
            self.assertFalse(self.dialog_visible())
            self.assertTrue(self.window.isVisible() and self.window.game_result_action.isEnabled())
            self.window._on_game_result(result)
            self.app.processEvents()
            self.assertFalse(self.dialog_visible())
            self.window.game_result_action.trigger()
            self.assertIs(self.window._game_result_dialog, dialog)
            self.assertTrue(self.dialog_visible())
        self.assertIs(self.game.game_result, result)
        self.assertEqual(before, (self.match.match_id, self.match.position.repetition_key(),
                                 self.match.position.get_move_history(), self.match.match_clock.snapshot_remaining(),
                                 self.saves.accepted))

    def test_manual_interrupt_only_opens_from_the_menu(self):
        self.begin()
        self.window.interrupt_match_action.trigger()
        run_events_for(20)
        self.assertIs(self.game.game_result.interruption, InterruptionOrigin.MANUAL)
        self.assertFalse(self.dialog_visible())
        self.window.game_result_action.trigger()
        self.assertTrue(self.dialog_visible())
        self.assertEqual(self.window._game_result_dialog.outcome_label.text(), "対局中断")

    def test_switch_and_exit_interruptions_do_not_publish_a_popup(self):
        self.begin()
        with patch.object(self.game, "_on_game_result", wraps=self.game._on_game_result) as notify:
            self.begin()
            run_events_for(20)
            self.assertIs(notify.call_args.args[0].interruption, InterruptionOrigin.NEW_GAME)
            self.assertIsNone(self.game.game_result)
            self.assertFalse(self.dialog_visible() or self.window.game_result_action.isEnabled())
            self.close()
            self.assertIs(notify.call_args.args[0].interruption, InterruptionOrigin.APPLICATION_EXIT)
        self.assertIsNone(self.window._queued_game_result_key)

    def test_late_notification_and_duplicate_do_not_open_the_wrong_result(self):
        self.begin()
        self.resign()
        old = self.game.game_result
        self.window._refresh_game_result_action()
        self.assertEqual(self.window._queued_game_result_key, old.key)
        self.begin({"black_name": "新しい先手"})
        self.window._on_game_result(old)
        run_events_for(20)
        self.assertFalse(self.dialog_visible() or self.window.game_result_action.isEnabled())
        self.resign()
        current = self.game.game_result
        self.window._on_game_result(old)
        self.window._on_game_result(current)
        self.wait(self.dialog_visible)
        self.assertIn("新しい先手", self.window._game_result_dialog.details.toPlainText())
        self.assertNotEqual(current.key, old.key)
        self.window._on_game_result(current)
        self.assertIsNone(self.window._queued_game_result_key)
        self.begin()
        self.assertFalse(self.dialog_visible())
        self.assertFalse(self.window._game_result_dialog.details.toPlainText())

    def test_active_modal_defers_popup_until_the_main_window_is_available(self):
        self.begin()
        modal = QDialog(self.window)
        modal.setModal(True)
        modal.show()
        self.app.processEvents()
        self.assertIs(self.app.activeModalWidget(), modal)
        self.resign()
        run_events_for(20)
        self.assertFalse(self.dialog_visible() or self.window.game_result_action.isEnabled())
        modal.reject()
        self.wait(self.dialog_visible)

    def test_wait_then_same_checkmate_gets_a_new_key_and_popup(self):
        record = json.loads((ROOT / "stage4-results/nnue-mate-history.json").read_text(encoding="utf-8"))
        self.begin()
        for text in record:
            self.assertTrue(self.game.submit_human_move(move_from_usi(text)))
        first = self.game.game_result
        self.assertEqual((first.placement_plies, first.battle_plies, first.undo_plies), (12, 32, 1))
        self.wait(self.dialog_visible)
        self.window.undo_button.click()
        self.assertIsNone(self.game.game_result)
        self.assertFalse(self.dialog_visible())
        self.assertEqual(len(self.match.position.move_history), 43)
        self.assertTrue(self.game.submit_human_move(move_from_usi(record[-1])))
        self.wait(self.dialog_visible)
        second = self.game.game_result
        self.assertEqual(second.result, first.result)
        self.assertEqual(second.match_id, first.match_id + 1)

    def test_existing_replay_hides_result_and_return_does_not_reopen_it(self):
        position = parse_ki2(standard_document()).record.initial_position.to_position()
        self.begin(position=position)
        self.resign()
        self.assertEqual(self.game.game_result.battle_plies, 0)
        self.wait(self.dialog_visible)
        self.assertTrue(self.window.request_current_replay())
        self.wait(lambda: self.window.replay_source() is not None)
        self.assertFalse(self.dialog_visible())
        self.assertFalse(self.window.game_result_action.isEnabled())
        self.window.leave_replay()
        run_events_for(20)
        self.assertFalse(self.dialog_visible())
        self.window.game_result_action.trigger()
        self.assertTrue(self.dialog_visible())

    def test_rematch_candidate_never_opens_popup_before_existing_decision(self):
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                self.begin({"mutual_entry_enabled": True, "mutual_entry_plies": 1,
                            "mutual_entry_adjudication": Adjudication.SWAP, "automatic_restart": automatic},
                           contested_position())
                old_id = self.match.match_id

                def decline(*_):
                    self.assertFalse(self.dialog_visible() or self.window.game_result_action.isEnabled())
                    return False

                with patch.object(self.game, "_confirm_rematch", side_effect=decline) as confirm:
                    self.assertTrue(self.game.submit_human_move(Move("6b", "5b")))
                    self.assertTrue(self.game.rematch_pending)
                    self.assertFalse(self.dialog_visible())
                    if automatic:
                        self.wait(lambda: self.match.match_id != old_id)
                        confirm.assert_not_called()
                        self.assertIsNone(self.game.game_result)
                        self.assertFalse(self.dialog_visible())
                    else:
                        self.wait(self.dialog_visible)
                        confirm.assert_called_once()
                        self.assertEqual(self.game.game_result.match_id, old_id)

    def test_result_is_visible_during_engine_reap_and_autosave(self):
        entered, release = Event(), Event()
        real_save = kifu_save_worker.save_autosave
        first_render = []
        original_present = self.window._present_game_result

        def hold(*args, **kwargs):
            entered.set()
            if not release.wait(6):
                raise RuntimeError("自動保存の試験待ちが時間切れ")
            return real_save(*args, **kwargs)

        def observe(result, display):
            first_render.append((bool(self.game._engines), self.saves.busy, self.match.capture_busy))
            original_present(result, display)

        with (self.use_engine("ignore_quit", quit_ms=500),
              patch.object(kifu_save_worker, "save_autosave", side_effect=hold),
              patch.object(self.window, "_present_game_result", side_effect=observe)):
            try:
                position = parse_ki2(standard_document()).record.initial_position.to_position()
                self.begin({"white_player": "AI", "white_engine_path": sys.executable,
                            "autosave": AutosaveSettings(True, self.root)}, position)
                self.wait(lambda: self.match.state == GameState.WAIT_HUMAN)
                engine = self.game.white_player
                self.resign()
                self.wait(lambda: self.dialog_visible() and entered.is_set())
                self.assertEqual(first_render, [(True, True, False)])
                self.assertEqual(self.game.game_result.undo_plies, 2)
                self.assertEqual(self.window._game_result_dialog.undo_button.text(), "2手戻して再開")
                self.assertNotIn("保存済み", self.window._game_result_dialog.details.toPlainText())
            finally:
                release.set()
            self.wait(lambda: not self.game._engines and not self.saves.busy)
            self.assertIsNone(engine._worker)
            self.assertFalse(engine.is_busy)
            loaded = load_ki2(next(self.root.glob("*.ki2")))
            self.assertEqual(loaded.record.plies, 0)

    def test_pending_ai_move_is_discarded_on_interrupt_or_engine_error(self):
        for mode in ("normal", "move_then_exit"):
            with self.subTest(mode=mode):
                timer = ManualTimer()
                self.match._schedule_ai_move = timer.arm
                with self.use_engine(mode):
                    self.begin({"black_player": "AI", "black_engine_path": sys.executable, "ai_move_min_ms": 1000})
                    if mode == "normal":
                        self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
                        self.game.interrupt_match()
                        self.assertIs(self.game.game_result.result.reason, EndReason.INTERRUPTED)
                        self.assertFalse(self.dialog_visible())
                    else:
                        self.wait(self.dialog_visible)
                        self.assertIs(self.game.game_result.result.reason, EndReason.ENGINE_ERROR)
                    self.assertTrue(timer.calls)
                    self.assertIsNone(timer.active)
                    self.assertIsNone(self.match._pending_ai_move)
                    self.assertEqual(self.game.game_result.placement_plies, 0)
                    self.assertFalse(self.match.position.move_history)
                    self.wait(lambda: not self.game._engines)

    def test_ai_vs_ai_uses_one_undo_and_can_end_with_a_visible_result(self):
        with self.use_engine("resign"):
            self.begin({"black_player": "AI", "black_engine_path": sys.executable,
                        "white_player": "AI", "white_engine_path": sys.executable})
            self.wait(self.dialog_visible)
            self.assertIs(self.game.game_result.result.reason, EndReason.RESIGNATION)
            self.assertEqual(self.game.game_result.undo_plies, 1)
            self.assertEqual(self.window._game_result_dialog.undo_button.text(), "1手戻して再開")

    def test_exit_during_pending_ai_move_reaps_timer_and_engine_without_popup(self):
        with self.use_engine("normal"):
            self.begin({"black_player": "AI", "black_engine_path": sys.executable, "ai_move_min_ms": 3000})
            self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
            engine = self.game.black_player
            timer = self.game._ai_move_timer
            self.assertTrue(timer.isActive())
            self.close()
        self.assertFalse(timer.isActive())
        self.assertIsNone(self.match._pending_ai_move)
        self.assertFalse(engine.is_busy)
        self.assertIsNone(engine._worker)
        self.assertFalse(self.match.position.move_history)
        self.assertIsNone(self.window._queued_game_result_key)
