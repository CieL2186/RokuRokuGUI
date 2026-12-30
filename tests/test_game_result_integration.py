from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, enumerate as threads
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_main_window, run_events_for, wait_for_qt
from source.controller.end_settings import Adjudication
from source.controller.match_controller import GameState
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.engine.usi_parser import move_from_usi
from source.gui import kifu_save_worker, replay_preparation
from source.gui.game_result_preferences import SHOW_GAME_RESULT_KEY, load_show_game_result
from source.gui.kifu_dialogs import KifuDialogs, SaveChoice
from source.gui.kifu_save_manager import AUTOSAVE_LIMIT, SAVE_HISTORY_LIMIT, AutoSaveState
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_writer import Ki2OutputFormat
from source.kifu.placement_file import load_placement_file
from test_impasse import contested_position
from test_ki2_reader import standard_document


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/usi_engine.py"


class GameResultIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory(prefix="roku-result-integration-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.preferences = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=self.preferences)
        self.addCleanup(destroy_main_window, self.window)
        self.window.show()
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.files = self.window.file_actions
        self.saves = self.files.saves
        self.addCleanup(self.close)

    def close(self):
        with (patch.object(self.files.dialogs, "choose_exit", return_value="cancel"),
              patch.object(self.files.dialogs, "confirm", return_value=True)):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.saves.busy and not self.game._engines)
        self.assertIsNone(self.window._game_result_dialog)
        self.assertFalse(list(self.root.rglob("*.tmp")))
        self.wait(lambda: not any(t.name.startswith(("ki2-save", "ki2-replay")) for t in threads()))
        self.preferences.sync()

    def wait(self, condition):
        self.assertTrue(wait_for_qt(condition, seconds=8), "GUIの処理待ちが時間切れ")

    def start(self, *, battle=True, position=None, **settings):
        if battle and position is None:
            position = parse_ki2(standard_document()).record.initial_position.to_position()
        self.game._request_new_game(settings, position)

    def resign(self):
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))

    def popup(self):
        self.wait(lambda: self.window._game_result_dialog is not None and self.window._game_result_dialog.isVisible())
        return self.window._game_result_dialog

    def use_engine(self, mode, **timeouts):
        factory = partial(AIWorker, arguments=("-u", str(FIXTURE), mode), timeouts=EngineTimeouts(**timeouts))
        return patch("source.controller.game_controller.AIWorker", factory)

    def test_replay_off_zero_plies_and_incomplete_placement_reason(self):
        self.start(battle=False, autosave=AutosaveSettings(True, self.root))
        self.resign()
        dialog = self.popup()
        self.assertTrue(dialog.replay_button.isEnabled())
        self.assertFalse(dialog.undo_button.isEnabled())
        self.assertFalse(dialog.replay_unavailable_label.text())
        self.wait(lambda: "保存済み" in dialog.autosave_label.text())
        saved, = self.root.glob("*.rrkifu")
        self.assertEqual(load_placement_file(saved).record.placement.plies, 0)
        self.start()
        self.resign()
        self.assertIs(self.popup(), dialog)
        self.assertIn("無効", dialog.autosave_label.text())
        self.assertTrue(dialog.replay_button.isEnabled())
        dialog.replay_button.click()
        self.assertFalse(dialog.isVisible())
        self.wait(lambda: self.window.replay_source() is not None)
        self.assertEqual(self.window._replay.ply, 0)
        self.assertFalse(list(self.root.glob("*.ki2")))
        self.window.leave_replay()
        run_events_for(15)
        self.assertFalse(dialog.isVisible())
        self.window.game_result_action.trigger()
        self.assertTrue(dialog.isVisible())

    def test_replay_available_during_autosave_after_engine_recovery_and_when_saved(self):
        entered, release = Event(), Event()
        save = kifu_save_worker.save_autosave

        def hold(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("保存の待機制御が時間切れ")
            return save(*args, **kwargs)

        with (self.use_engine("ignore_quit", quit_ms=650),
              patch.object(kifu_save_worker, "save_autosave", side_effect=hold)):
            try:
                self.start(white_player="AI", white_engine_path=sys.executable,
                           autosave=AutosaveSettings(True, self.root))
                self.wait(lambda: self.match.state == GameState.WAIT_HUMAN)
                self.resign()
                dialog = self.popup()
                self.assertFalse(dialog.replay_button.isEnabled())
                self.assertIn("回収完了後", dialog.replay_unavailable_label.text())
                self.wait(lambda: entered.is_set() and dialog.replay_button.isEnabled())
                self.assertIn("保存中", dialog.autosave_label.text())
                dialog.replay_button.click()
                self.wait(lambda: self.window.replay_source() is not None)
                self.assertTrue(self.saves.busy)
            finally:
                release.set()
            self.wait(lambda: not self.saves.busy)
        self.window.leave_replay()
        self.window.game_result_action.trigger()
        self.assertIn("保存済み", dialog.autosave_label.text())
        self.assertTrue(dialog.replay_button.isEnabled())
        saved, = self.root.glob("*.ki2")
        self.assertEqual(load_ki2(saved).record.plies, 0)

    def test_replay_failure_cancel_and_late_completion_restore_only_current_result(self):
        self.start()
        self.resign()
        dialog = self.popup()
        result = self.game.game_result
        entered, release = Event(), Event()

        def fail(*_args, **_kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("閲覧準備の試験待ちが時間切れ")
            raise ValueError("検証用の閲覧準備失敗")

        with patch.object(replay_preparation, "prepare_replay", side_effect=fail):
            try:
                dialog.replay_button.click()
                self.wait(entered.is_set)
                number = self.window._replay_request.number
                dialog.replay_requested.emit(result.key)
                self.assertFalse(self.window.request_current_replay())
                self.assertEqual(self.window._replay_request.number, number)
                self.window.replay_notice_button.click()
                self.assertIs(self.popup(), dialog)
                self.assertIs(self.game.game_result, result)
            finally:
                release.set()
            self.wait(lambda: not self.window._replay_preparation.busy)
            dialog.replay_button.click()
            self.assertIs(self.popup(), dialog)
            self.assertIn("検証用の閲覧準備失敗", self.window.replay_notice_label.text())

        dialog.replay_button.click()
        self.wait(lambda: self.window.replay_source() is not None)
        self.window._on_game_result(result)
        self.window._on_replay_prepared(number, None, ValueError("古い結果"))
        self.window.leave_replay()
        self.assertFalse(dialog.isVisible())

    def test_terminal_undo_restores_clock_and_separates_replayed_save(self):
        moves = json.loads((ROOT / "stage4-results/nnue-mate-history.json").read_text(encoding="utf-8"))
        self.start(battle=False, time_mode="increment", black_main_time_min=1, white_main_time_min=1,
                   black_increment_sec=1, white_increment_sec=1, autosave=AutosaveSettings(True, self.root))
        for text in moves[:-1]:
            self.assertTrue(self.game.submit_human_move(move_from_usi(text)))
        clock_before = self.match.match_clock.snapshot_remaining()
        self.assertTrue(self.game.submit_human_move(move_from_usi(moves[-1])))
        dialog = self.popup()
        first = self.game.game_result
        self.wait(lambda: self.saves.auto_state(first.key) is AutoSaveState.SAVED)
        first_file, = self.root.glob("*.ki2")
        first_bytes = first_file.read_bytes()
        self.assertEqual(dialog.undo_button.text(), "1手戻して再開")
        dialog.undo_button.click()
        self.assertIsNone(self.game.game_result)
        self.assertFalse(dialog.isVisible())
        self.assertEqual(self.match.match_clock.snapshot_remaining(), clock_before)
        self.assertEqual(len(self.match.position.move_history), len(moves) - 1)
        self.assertTrue(self.game.submit_human_move(move_from_usi(moves[-1])))
        self.assertIs(self.popup(), dialog)
        second = self.game.game_result
        self.assertNotEqual(first.key, second.key)
        self.wait(lambda: self.saves.auto_state(second.key) is AutoSaveState.SAVED)
        self.assertEqual(first_file.read_bytes(), first_bytes)
        self.assertEqual(len(list(self.root.glob("*.ki2"))), 2)
        self.assertEqual({load_ki2(path).record.plies for path in self.root.glob("*.ki2")}, {32})

    def test_undo_during_engine_reap_is_queued_once_and_keeps_ai_pacing(self):
        with self.use_engine("ignore_quit", quit_ms=650):
            self.start(battle=False, white_player="AI", white_engine_path=sys.executable, ai_move_min_ms=500)
            self.wait(lambda: self.match.state == GameState.WAIT_HUMAN)
            self.assertTrue(self.game.submit_human_move(move_from_usi("K*6f")))
            self.wait(lambda: self.match.state == GameState.WAIT_HUMAN and len(self.match.position.move_history) == 2)
            self.resign()
            dialog = self.popup()
            key = self.game.game_result.key
            self.assertEqual(dialog.undo_button.text(), "2手戻して再開")
            self.assertTrue(dialog.undo_button.isEnabled())
            dialog.undo_button.click()
            self.assertFalse(dialog.isVisible())
            queued = self.game._after_reap
            self.assertIsNotNone(queued)
            dialog.undo_requested.emit(key)
            self.window.undo_button.click()
            self.assertIs(self.game._after_reap, queued)
            self.wait(lambda: self.match.match_id != key[1] and self.match.state == GameState.WAIT_HUMAN)
            self.assertEqual(self.match.position.phase, "配置")
            self.assertFalse(self.match.position.move_history)
            self.assertEqual(self.match._ai_move_min_ms, 500)
            self.assertIsNone(self.game.game_result)

    def test_ai_vs_ai_undo_restores_one_ply_before_new_search(self):
        with self.use_engine("resign_after_two"):
            self.start(battle=False, black_player="AI", white_player="AI",
                       black_engine_path=sys.executable, white_engine_path=sys.executable)
            dialog = self.popup()
            self.assertEqual(dialog.undo_button.text(), "1手戻して再開")
            self.assertTrue(dialog.undo_button.isEnabled())
            self.assertEqual(len(self.match.position.move_history), 2)
            first_key = self.game.game_result.key
            lengths = []
            original_start = self.game._start_engines

            def observe_start():
                lengths.append(len(self.match.position.move_history))
                original_start()

            with patch.object(self.game, "_start_engines", side_effect=observe_start):
                dialog.undo_button.click()
                self.wait(lambda: self.match.match_id != first_key[1])
            self.assertEqual(lengths, [1])
            self.popup()

    def test_popup_new_game_cancel_capacity_refusal_actual_start_and_stale_action(self):
        self.start(battle=False)
        self.resign()
        dialog = self.popup()
        settings = self.window.match_setting_dialog
        settings.black_human_radio.setChecked(True)
        settings.white_human_radio.setChecked(True)
        original_result = self.game.game_result
        before = self.window.save_identity(), self.match.match_clock.snapshot_remaining()
        observations = []

        def cancel():
            observations.append((settings.isVisible(), dialog.isVisible(), settings.show_game_result_check.isChecked()))
            self.window.match_action.trigger()
            dialog.new_game_requested.emit(original_result.key)
            settings.show_game_result_check.setChecked(False)
            settings.reject()

        QTimer.singleShot(0, settings, cancel)
        dialog.new_game_button.click()
        self.assertIs(self.popup(), dialog)
        self.assertEqual(observations, [(True, False, True)])
        self.assertEqual(before, (self.window.save_identity(), self.match.match_clock.snapshot_remaining()))
        self.assertFalse(self.preferences.contains(SHOW_GAME_RESULT_KEY))

        with patch.object(self.window, "_confirm_autosave_capacity", return_value=False):
            QTimer.singleShot(0, settings, settings.accept)
            dialog.new_game_button.click()
        self.assertIs(self.popup(), dialog)
        self.assertIs(self.game.game_result, original_result)

        QTimer.singleShot(0, settings, settings.accept)
        dialog.new_game_button.click()
        self.assertFalse(dialog.isVisible())
        self.assertIsNone(self.game.game_result)
        self.assertTrue(load_show_game_result(self.preferences))
        self.resign()
        self.assertIs(self.popup(), dialog)
        for signal in (dialog.replay_requested, dialog.new_game_requested, dialog.undo_requested):
            signal.emit(original_result.key)
        self.assertTrue(dialog.isVisible())
        self.assertFalse(self.window._match_dialog_active or self.window._replay_request)

    def test_failed_autosave_opens_details_for_same_game_and_retry_updates_result(self):
        self.start(autosave=AutosaveSettings(True, self.root / "missing"))
        self.resign()
        dialog = self.popup()
        key = self.game.game_result.key
        event = self.game._terminal_capture
        self.wait(lambda: self.saves.auto_state(key) is AutoSaveState.FAILED)
        another_key = (key[0], key[1] + 1)
        self.assertTrue(self.saves.submit_auto(replace(event, key=another_key)))
        self.wait(lambda: self.saves.auto_state(another_key) is AutoSaveState.FAILED)
        self.wait(lambda: dialog.autosave_details_button.isVisible())
        self.assertIn("保存失敗", dialog.autosave_label.text())
        dialog.autosave_details_button.click()
        details = self.window._autosave_details
        self.assertEqual(details.failed_games.currentData(), key)
        with patch.object(KifuDialogs, "choose_directory", return_value=self.root):
            details.retry_button.click()
        self.wait(lambda: not self.saves.busy)
        self.wait(lambda: "保存済み" in dialog.autosave_label.text())
        self.assertEqual(self.saves.auto_state(key), AutoSaveState.SAVED)
        self.assertEqual(self.saves.auto_state(another_key), AutoSaveState.FAILED)
        self.assertFalse(dialog.autosave_details_button.isVisible())
        saved, = self.root.glob("*.ki2")
        self.assertEqual(load_ki2(saved).record, self.game.capture_game_record().record)

    def test_manual_save_does_not_change_current_autosave_status(self):
        self.start()
        self.resign()
        dialog = self.popup()
        path = self.root / "manual.ki2"
        entered, release = Event(), Event()
        save = kifu_save_worker.save_ki2

        def hold(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("手動保存の待機制御が時間切れ")
            return save(*args, **kwargs)

        with (patch.object(self.files.dialogs, "choose_save",
                           return_value=SaveChoice(str(path), Ki2OutputFormat.ENRICHED)),
              patch.object(kifu_save_worker, "save_ki2", side_effect=hold)):
            try:
                self.assertTrue(self.files.save())
                self.wait(lambda: entered.is_set() and not dialog.replay_button.isEnabled())
                self.assertIn("棋譜の保存中", dialog.replay_unavailable_label.text())
            finally:
                release.set()
            self.wait(lambda: not self.saves.busy and dialog.replay_button.isEnabled())
        self.assertIn("無効", dialog.autosave_label.text())
        self.assertIsNone(self.saves.auto_state(self.game.game_result.key))
        self.assertEqual(load_ki2(path).record.plies, 0)

    def test_current_save_is_waiting_then_cancelled_despite_older_success(self):
        entered, release = Event(), Event()
        save = kifu_save_worker.save_autosave

        def hold_first(event, *args, **kwargs):
            if not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("先の局の保存待ちが時間切れ")
            return save(event, *args, **kwargs)

        with patch.object(kifu_save_worker, "save_autosave", side_effect=hold_first):
            try:
                self.start(autosave=AutosaveSettings(True, self.root))
                self.resign()
                older = self.game.game_result.key
                self.wait(entered.is_set)
                self.start(autosave=AutosaveSettings(True, self.root))
                self.resign()
                current = self.game.game_result.key
                dialog = self.popup()
                self.assertEqual(self.saves.auto_state(older), AutoSaveState.SAVING)
                self.assertEqual(self.saves.auto_state(current), AutoSaveState.WAITING)
                self.assertIn("保存待機中", dialog.autosave_label.text())
                # Only the older job publishes. Finish it before rejecting subsequent dispatches.
                with patch.object(self.saves, "_take_next", return_value=None):
                    release.set()
                    self.wait(lambda: self.saves.auto_state(older) is AutoSaveState.SAVED)
                    self.assertIn("保存待機中", dialog.autosave_label.text())
                    self.saves.seal(discard=True)
                    self.wait(lambda: "取消" in dialog.autosave_label.text())
                self.assertEqual(self.saves.auto_state(current), AutoSaveState.CANCELLED)
            finally:
                release.set()

    def test_queue_refusal_is_not_failure_and_history_keeps_the_current_key(self):
        self.start(autosave=AutosaveSettings(True, self.root))
        self.resign()
        key = self.game.game_result.key
        saved_event = self.game._terminal_capture
        dialog = self.popup()
        self.wait(lambda: "保存済み" in dialog.autosave_label.text())

        for index in range(SAVE_HISTORY_LIMIT * 2):
            older_than_next_live = (key[0], key[1] + index + 1)
            self.assertFalse(self.saves.submit_auto(replace(saved_event, key=older_than_next_live, captured=None)))
        self.assertEqual(len(self.saves._auto_outcomes), SAVE_HISTORY_LIMIT)
        self.assertIsNone(self.saves.auto_state((key[0], key[1] + 1)))
        self.assertEqual(self.saves.auto_state(key), AutoSaveState.SAVED)
        self.assertIn("保存済み", dialog.autosave_label.text())

        with patch.object(self.saves, "_take_next", return_value=None):
            for series in range(key[0] + 1, key[0] + AUTOSAVE_LIMIT + 1):
                self.assertTrue(self.saves.submit_auto(replace(saved_event, key=(series, 1))))
                self.start(battle=False)
            self.start(autosave=AutosaveSettings(True, self.root))
            self.resign()
            current = self.game.game_result.key
            self.assertIn("未受付", self.popup().autosave_label.text())
            self.assertEqual(self.saves.auto_state(current), AutoSaveState.UNACCEPTED)
            self.assertEqual(self.saves.failed, 0)
            self.saves.seal(discard=True)

    def test_result_setting_persists_off_and_is_independent_of_zero_ai_delay(self):
        settings = self.window.match_setting_dialog
        observations = []

        def start_off():
            observations.append(settings.show_game_result_check.isChecked())
            settings.black_human_radio.setChecked(True)
            settings.white_human_radio.setChecked(True)
            settings.show_game_result_check.setChecked(False)
            settings.load_ai_move_min_ms(0)
            settings.accept()

        QTimer.singleShot(0, settings, start_off)
        self.window.match_action.trigger()
        self.assertEqual(observations, [True])
        self.assertEqual(self.match._ai_move_min_ms, 0)
        self.preferences.sync()
        reopened = QSettings(self.preferences.fileName(), QSettings.Format.IniFormat)
        self.assertFalse(load_show_game_result(reopened))
        self.resign()
        run_events_for(20)
        self.assertIsNone(self.window._game_result_dialog)
        self.window.game_result_action.trigger()
        self.popup()

        def cancel_edit():
            observations.append(settings.show_game_result_check.isChecked())
            settings.show_game_result_check.setChecked(True)
            settings.reject()

        QTimer.singleShot(0, settings, cancel_edit)
        self.window._game_result_dialog.new_game_button.click()
        self.popup()
        self.assertEqual(observations, [True, False])
        self.assertFalse(load_show_game_result(reopened))
        self.assertFalse(self.game.game_result.auto_display)
        for raw in ("false", "true", "0", "off", 0, ["false"], ""):
            with self.subTest(raw=raw):
                reopened.setValue(SHOW_GAME_RESULT_KEY, raw)
                self.assertEqual(load_show_game_result(reopened), raw != "false")

    def test_rematch_on_hold_cancel_then_show_once(self):
        with patch.object(self.game, "_autosave_backlogged", return_value=True):
            self.start(position=contested_position(), mutual_entry_enabled=True, mutual_entry_plies=1,
                       mutual_entry_adjudication=Adjudication.SWAP, automatic_restart=True,
                       autosave=AutosaveSettings(True, self.root))
            self.assertTrue(self.game.submit_human_move(Move("6b", "5b")))
            self.wait(lambda: self.game.rematch_held_for_autosave)
            self.assertIsNone(self.window._game_result_dialog)
            self.assertFalse(self.window.game_result_action.isEnabled())
            self.window.interrupt_match_action.trigger()
            dialog = self.popup()
            result = self.game.game_result
            dialog.close_button.click()
            self.window._on_game_result(result)
            run_events_for(20)
            self.assertFalse(dialog.isVisible())

    def test_confirm_and_automatic_swap_inherit_off_and_pacing(self):
        for automatic in (False, True):
            with self.subTest(automatic=automatic), patch.object(self.game, "_confirm_rematch", return_value=True) as ask:
                self.start(position=contested_position(), black_name="先手例", white_name="後手例",
                           mutual_entry_enabled=True, mutual_entry_plies=1,
                           mutual_entry_adjudication=Adjudication.SWAP, automatic_restart=automatic,
                           ai_move_min_ms=2000, show_game_result=False)
                old_id = self.match.match_id
                self.assertTrue(self.game.submit_human_move(Move("6b", "5b")))
                self.wait(lambda: self.match.match_id != old_id)
                self.assertEqual(ask.call_count, int(not automatic))
                self.assertEqual(self.match._ai_move_min_ms, 2000)
                self.resign()
                run_events_for(20)
                dialog = self.window._game_result_dialog
                self.assertTrue(dialog is None or not dialog.isVisible())
                self.assertFalse(self.game.game_result.auto_display)
                self.assertEqual(self.game.game_result.black_name, "後手例")
                self.window.game_result_action.trigger()
                self.popup()

    def test_automatic_restart_limit_releases_terminal_result(self):
        self.start(position=contested_position(), mutual_entry_enabled=True, mutual_entry_plies=1,
                   mutual_entry_adjudication=Adjudication.RESTART, automatic_restart=True, restart_limit=1)
        self.game._automatic_restarts = 1
        self.assertTrue(self.game.submit_human_move(Move("6b", "5b")))
        self.assertTrue(self.game.rematch_pending)
        self.assertFalse(self.window.game_result_action.isEnabled())
        self.popup()
        self.assertFalse(self.game.rematch_pending)
        self.assertIn("上限に達しました", self.game._status_text)

    def test_held_automatic_swap_resumes_after_save_status_change_without_popup(self):
        with patch.object(self.game, "_autosave_backlogged", return_value=True) as backlog:
            self.start(position=contested_position(), mutual_entry_enabled=True, mutual_entry_plies=1,
                       mutual_entry_adjudication=Adjudication.SWAP, automatic_restart=True,
                       autosave=AutosaveSettings(True, self.root))
            self.assertTrue(self.game.submit_human_move(Move("6b", "5b")))
            self.wait(lambda: self.game.rematch_held_for_autosave)
            key = self.game.game_result.key
            self.assertFalse(self.window.game_result_action.isEnabled())
            backlog.return_value = False
            self.saves.changed.emit()
            self.wait(lambda: self.match.match_id != key[1] and not self.saves.busy)
        self.assertIsNone(self.game.game_result)
        self.assertIsNone(self.window._game_result_dialog)
        self.assertEqual(self.saves.auto_state(key), AutoSaveState.SAVED)

    def test_new_game_from_popup_preserves_old_running_autosave(self):
        entered, release = Event(), Event()
        save = kifu_save_worker.save_autosave

        def hold(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("切替前の保存待ちが時間切れ")
            return save(*args, **kwargs)

        with patch.object(kifu_save_worker, "save_autosave", side_effect=hold):
            try:
                self.start(autosave=AutosaveSettings(True, self.root))
                self.resign()
                key = self.game.game_result.key
                old_record = self.game._terminal_capture.captured.record
                dialog = self.popup()
                self.wait(entered.is_set)
                settings = self.window.match_setting_dialog
                settings.black_human_radio.setChecked(True)
                settings.white_human_radio.setChecked(True)
                QTimer.singleShot(0, settings, settings.accept)
                dialog.new_game_button.click()
                self.assertIsNone(self.game.game_result)
                self.assertFalse(dialog.isVisible())
                self.assertEqual(self.saves.auto_state(key), AutoSaveState.SAVING)
            finally:
                release.set()
            self.wait(lambda: self.saves.auto_state(key) is AutoSaveState.SAVED)
        saved, = self.root.glob("*.ki2")
        self.assertEqual(load_ki2(saved).record, old_record)
        self.resign()
        self.assertIn("無効", self.popup().autosave_label.text())

    def test_rejected_undo_and_avoided_exit_keep_same_visible_result(self):
        self.start(battle=False)
        self.assertTrue(self.game.submit_human_move(move_from_usi("K*6f")))
        self.resign()
        dialog = self.popup()
        result = self.game.game_result
        with patch.object(self.match, "undo_moves", return_value=0) as undo:
            dialog.undo_button.click()
            self.assertIs(self.popup(), dialog)
            undo.assert_called_once_with(1, defer_start=True)
        self.assertIs(self.game.game_result, result)
        with patch.object(self.files, "may_close", return_value=False):
            self.assertFalse(self.window.close())
        self.assertTrue(dialog.isVisible())
        self.assertIs(self.game.game_result, result)

    def test_enabled_popup_actions_preserve_tab_enter_and_escape(self):
        self.start()
        self.resign()
        dialog = self.popup()
        result = self.game.game_result
        dialog.details.setFocus()
        self.app.processEvents()
        QTest.keyClick(dialog.details, Qt.Key.Key_Tab)
        self.assertTrue(dialog.replay_button.hasFocus())
        QTest.keyClick(dialog.replay_button, Qt.Key.Key_Return)
        self.assertFalse(dialog.isVisible())
        self.assertIsNone(self.window._replay_request)
        self.window.game_result_action.trigger()
        self.assertTrue(dialog.new_game_button.isEnabled())
        QTest.keyClick(dialog.new_game_button, Qt.Key.Key_Escape)
        self.assertFalse(dialog.isVisible())
        self.assertFalse(self.window._match_dialog_active)
        self.assertIs(self.game.game_result, result)
