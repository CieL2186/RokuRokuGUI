from functools import partial
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_main_window, wait_for_qt
from source.controller.match_controller import GameState
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.gui.kifu_dialogs import SaveChoice
from source.gui.kifu_save_manager import AutoSaveState
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, PlacementOutputFormat, save_ki2
from source.kifu.model import RecordedEndReason, RecordState
from source.kifu.placement_file import load_placement_file
from test_ai_move_pacing import ManualTimer
from test_placement_record import TEST_ENGINE, standard_moves


class PlacementFileGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.preferences = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=self.preferences)
        self.window.show()
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.actions = self.window.file_actions
        self.dialogs = self.actions.dialogs
        self.saves = self.actions.saves
        self.addCleanup(self.close)

    def wait(self, condition):
        self.assertTrue(wait_for_qt(condition, seconds=8), "Qtの処理待ちが時間切れ")

    def close(self):
        with (patch.object(self.dialogs, "choose_exit", return_value="cancel"),
              patch.object(self.dialogs, "confirm", return_value=True)):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.saves.busy and not self.game._engines
                      and not self.window._replay_preparation.busy)
        self.assertFalse(list(self.root.rglob("*.tmp")))
        destroy_main_window(self.window)

    def place(self, moves):
        for move in moves:
            self.assertTrue(self.game.submit_human_move(move.to_move()))

    def begin_save(self, path, mode):
        with patch.object(self.dialogs, "choose_save", return_value=SaveChoice(str(path), mode)):
            return self.actions.save()

    def test_load_partial_summary_and_resave_frozen_record(self):
        self.game.new_game_from_settings({})
        self.place(standard_moves()[:1])
        initial = self.root / "initial.rrkifu"
        self.assertTrue(self.begin_save(initial, PlacementOutputFormat.JSON))
        self.wait(lambda: self.actions.saving is None)
        self.game.undo_move()
        self.game.interrupt_match()
        self.assertTrue(self.window.request_file_replay(initial))
        self.wait(lambda: "配置棋譜を読み込みました" in self.window.replay_notice_label.text())
        self.assertEqual((self.window._replay.ply, self.window._replay.total_plies), (0, 1))
        self.assertEqual(self.window.replay_source().record.placement.plies, 1)
        copy = self.root / "copy.rrkifu"
        self.assertTrue(self.begin_save(copy, PlacementOutputFormat.JSON))
        self.wait(lambda: self.actions.saving is None and copy.exists())
        self.assertEqual(load_placement_file(initial).record, load_placement_file(copy).record)
        self.assertEqual(load_placement_file(copy).record.placement.plies, 1)
        self.assertFalse(self.game.position.move_history)

    def test_last_placement_during_dialog_reselects_format_without_recapture(self):
        moves = standard_moves()
        self.place(moves[:-1])
        partial = self.root / "unwritten.rrkifu"
        intended = self.root / "completed.ki2"
        decisions = []

        def choose(_name, *, basic_only, placement_only):
            decisions.append(placement_only)
            if placement_only:
                self.place(moves[-1:])
                return SaveChoice(str(partial), PlacementOutputFormat.JSON)
            self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
            return SaveChoice(str(intended), Ki2OutputFormat.ENRICHED)

        with (patch.object(self.dialogs, "choose_save", side_effect=choose),
              patch.object(self.game, "capture_match_record", wraps=self.game.capture_match_record) as capture):
            self.assertTrue(self.actions.save())
            capture.assert_called_once()
        self.wait(lambda: self.actions.saving is None and intended.exists())
        self.assertEqual(decisions, [True, False])
        self.assertFalse(partial.exists())
        loaded = load_ki2(intended)
        self.assertEqual(loaded.metadata_version, 2)
        self.assertEqual(loaded.record.placement.moves, moves)
        self.assertEqual(loaded.record.plies, 0)
        self.assertEqual(len(self.game.position.move_history), 13)

    def test_waiting_paused_snapshot_and_cancelled_partial_save(self):
        timer = ManualTimer()
        now = [0.0]
        self.match._now = lambda: now[0]
        self.match._schedule_ai_move = timer.arm
        engine = partial(AIWorker, arguments=("-u", str(TEST_ENGINE), "normal"),
                         timeouts=EngineTimeouts(initialization_ms=3000, stop_ms=500, quit_ms=500))
        with patch("source.controller.game_controller.AIWorker", engine):
            self.game.new_game_from_settings({
                "black_player": "AI", "black_engine_path": sys.executable, "ai_move_min_ms": 1000,
            })
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
        self.assertTrue(self.game.pause_match())
        entered, release = Event(), Event()

        def gated(plan, **kwargs):
            entered.set()
            if not release.wait(6):
                raise RuntimeError("保存開始の待ち時間を超過")
            return save_ki2(plan, **kwargs)

        saved = self.root / "paused.rrkifu"
        with patch("source.gui.kifu_save_worker.save_ki2", side_effect=gated):
            try:
                self.assertTrue(self.begin_save(saved, PlacementOutputFormat.JSON))
                self.wait(entered.is_set)
                self.assertTrue(self.game.resume_match())
                now[0] = 1.0
                timer.active()
                self.assertEqual(len(self.game.position.move_history), 1)
            finally:
                release.set()
            self.wait(lambda: self.actions.saving is None and saved.exists())
        self.assertEqual(load_placement_file(saved).record.placement.plies, 0)

        entered.clear()
        release.clear()
        cancelled = self.root / "cancelled.rrkifu"
        with patch("source.gui.kifu_save_worker.save_ki2", side_effect=gated):
            try:
                self.assertTrue(self.begin_save(cancelled, PlacementOutputFormat.JSON))
                self.wait(entered.is_set)
                self.actions._cancel_save()
            finally:
                release.set()
            self.wait(lambda: self.actions.saving is None)
        self.assertFalse(cancelled.exists())

    def test_partial_autosave_failure_retry_and_explicit_end_preserve_source(self):
        pending = self.root / "missing"
        self.game.new_game_from_settings({"autosave": AutosaveSettings(True, pending), "black_name": "旧局"})
        self.place(standard_moves()[:1])
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        key = self.game.game_result.key
        self.wait(lambda: self.saves.auto_state(key) is AutoSaveState.FAILED)
        self.game.new_game_from_settings({"black_name": "新局"})
        self.assertTrue(self.saves.retry(key, self.root))
        self.wait(lambda: self.saves.auto_state(key) is AutoSaveState.SAVED)
        path, = self.root.glob("*.rrkifu")
        loaded = load_placement_file(path)
        self.assertEqual(loaded.record.black.name, "旧局")
        self.assertEqual(loaded.record.placement.plies, 1)
        self.assertIs(loaded.record.result.reason, RecordedEndReason.RESIGNATION)
        self.assertEqual(self.game.capture_match_record().record.placement.plies, 0)

    def test_basic_v1_approval_never_allows_placement_loss_or_partial_format_switch(self):
        old_approval = AutosaveSettings(True, self.root, Ki2OutputFormat.BASIC, True, 1)
        self.game.new_game_from_settings({"autosave": old_approval})
        self.game.interrupt_match()
        self.assertFalse(self.saves.busy)
        self.assertFalse(list(self.root.glob("*.rrkifu")))
        self.game.new_game_from_settings({"autosave": old_approval})
        self.place(standard_moves())
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        key = self.game.game_result.key
        self.wait(lambda: self.saves.auto_state(key) is AutoSaveState.FAILED)
        self.assertFalse(list(self.root.glob("*.ki2")))
        self.assertEqual(self.game._terminal_capture.captured.record.placement.plies, 12)

    def test_incomplete_exit_saves_once_in_reserved_slot(self):
        self.game.new_game_from_settings({"autosave": AutosaveSettings(True, self.root, interrupted=True)})
        self.place(standard_moves()[:4])
        with patch.object(self.dialogs, "choose_exit", return_value="wait") as choose:
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.saves.busy)
        choose.assert_called_once()
        self.assertTrue(self.game._terminal_capture.closing)
        self.assertEqual(self.saves.succeeded, 1)
        path, = self.root.glob("*.rrkifu")
        record = load_placement_file(path).record
        self.assertIs(record.result.state, RecordState.INTERRUPTED)
        self.assertEqual(record.placement.plies, 4)
