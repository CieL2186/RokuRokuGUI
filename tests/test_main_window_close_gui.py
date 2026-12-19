from functools import partial
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import enumerate as running_threads
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, wait_for_qt
from source.controller.analysis_controller import AnalysisEngine, AnalysisState
from source.controller.record_analysis_controller import RecordAnalysisState
from source.engine.ai_worker import AIWorker
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from test_analysis_controller import FIXTURE as ANALYSIS_ENGINE, MULTIPV
from test_analysis_session import history_replay
from test_engine_communication import FIXTURE as MATCH_ENGINE
from test_record_analysis import between


class MainWindowCloseGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="roku-close-gui-")))
        self.window = MainWindow(kifu_settings=QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat))
        self.window.show()
        self.enterContext(patch.object(self.window.file_actions.dialogs, "confirm", return_value=True))
        self.enterContext(patch.object(self.window.file_actions.dialogs, "choose_exit", return_value="cancel"))
        self.addCleanup(self.finish)
        self.game = self.window.controller
        self.batch = self.window.record_analysis_controller
        self.refresh = self.window._match_action_refresh
        self.log = self.root / "usi.log"
        self.initial_threads = set(running_threads())

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=8), "Qtの処理待ちが時間切れ")

    def finish(self):
        if self.window.isVisible():
            self.window.close()
        self.wait(lambda: not self.window.isVisible())
        destroy_widgets(self.window, self.window.debug_window)

    def check_close(self):
        window = self.window
        with patch.object(self.refresh, "start", wraps=self.refresh.start) as reserve:
            window.close()
            self.assertTrue(window._closing_window)
            # Inspect the timer before waiting can dispatch a zero-delay update.
            self.assertFalse(self.refresh.isActive())
            self.wait(lambda: not window.isVisible())
            self.assertFalse(self.refresh.isActive())
            reserve.assert_not_called()
        self.assertFalse(self.game._engines or window.analysis_controller.busy or self.batch.busy)
        self.assertFalse(window._replay_preparation.busy or window._record_io.busy or window.file_actions.saves.busy)
        self.assertFalse(window.analysis_panel.busy or window.search_panel.busy or window.debug_window.export_busy)
        timers = [window.clock_timer, window._search_timer, window._close_retry, window._replay_preparation._timer,
                  window.file_actions.saves.worker._timer]
        if self.game._ai_move_timer is not None:
            timers.append(self.game._ai_move_timer)
        for controller in (window.analysis_controller, self.batch._search):
            timers.extend((controller._debounce, controller._reaper))
        if window._record_analysis_panel is not None:
            panel = window.record_analysis_panel
            timers.append(panel._pv_timer)
            self.assertFalse(panel.busy)
        self.assertFalse(any(timer.isActive() for timer in timers))
        worker_prefixes = ("ki2-", "record-analysis", "pv-", "analysis-pv-", "debug-log-save")
        self.wait(lambda: not any(t not in self.initial_threads and t.name.startswith(worker_prefixes)
                                  for t in running_threads()))
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def commands(self, prefix):
        if not self.log.exists():
            return []
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line.startswith(prefix)]

    def start_match_engine(self):
        logs = []
        self.game._debug_log_callback = logs.append
        factory = partial(AIWorker, arguments=("-u", str(MATCH_ENGINE), "hold"))
        with patch("source.controller.game_controller.AIWorker", factory):
            self.game.new_game_from_settings({"black_player": "AI", "black_engine_path": sys.executable})
        self.wait(lambda: "[black] > go depth 1" in logs)
        return self.game.black_player, logs

    def open_replay(self):
        kifu = self.root / "game.ki2"
        save_ki2(Ki2SavePlan(history_replay(games_plies=16).prepared.source, kifu, Ki2OutputFormat.ENRICHED))
        with patch.object(self.window.file_actions.dialogs, "choose_open", return_value=kifu):
            self.window.open_kifu_action.trigger()
        self.wait(lambda: self.window._replay is not None)
        self.window.seek_replay(13)
        self.assertEqual(self.window._replay.ply, 13)
        return kifu

    def engine(self, mode="normal"):
        return AnalysisEngine(sys._base_executable,
                              ("-u", str(ANALYSIS_ENGINE), str(self.log), str(self.root / "gate"), mode, MULTIPV))

    def start_batch(self):
        self.open_replay()
        self.assertTrue(self.window.show_record_analysis())
        self.assertTrue(self.batch.open(self.window._replay.prepared, self.engine("record_stop_at_boundary"),
                                       selection=between(11, 12)))
        self.wait(lambda: len(self.commands("go ")) == 2)
        self.assertEqual(self.batch.current_ply, 12)
        self.assertEqual(self.batch.analysis.processed_count, 1)

    def test_close_unstarted_match(self):
        self.assertTrue(self.game.match_controller.is_unstarted)
        self.check_close()

    def test_close_active_match(self):
        player, logs = self.start_match_engine()
        self.assertTrue(player.is_busy)
        self.check_close()
        self.assertIsNone(player._worker)
        self.assertEqual(logs.count("[black] > stop"), 1)
        self.assertEqual(logs.count("[black] > quit"), 1)

    def test_close_paused_match(self):
        player, logs = self.start_match_engine()
        self.assertTrue(self.game.pause_match())
        self.wait(self.game.can_resume_match)
        self.assertTrue(player.is_busy)
        self.check_close()
        self.assertIsNone(player._worker)
        self.assertEqual(logs.count("[black] > stop"), 1)
        self.assertEqual(logs.count("[black] > quit"), 1)

    def test_close_ended_match_with_update_pending(self):
        self.game.new_game_from_settings({})
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))
        self.assertTrue(self.game.is_ended() and self.refresh.isActive())
        self.check_close()

    def test_close_during_replay(self):
        kifu = self.open_replay()
        original = kifu.read_bytes()
        self.check_close()
        self.assertEqual(kifu.read_bytes(), original)

    def test_close_after_leaving_replay(self):
        self.open_replay()
        self.window.leave_replay()
        self.assertIsNone(self.window._replay)
        self.check_close()

    def test_close_during_ai_study(self):
        self.open_replay()
        settings = AnalysisSearchSettings(AnalysisSearchMode.INFINITE)
        with patch.object(self.window, "_choose_analysis_settings", return_value=(self.engine(), settings)):
            self.window.analysis_action.trigger()
        self.wait(lambda: self.window._analysis is not None and bool(self.commands("go infinite")))
        self.assertIs(self.window.analysis_controller.state, AnalysisState.SEARCHING)
        self.check_close()
        self.assertEqual(self.commands("stop"), ["stop"])
        self.assertEqual(self.commands("quit"), ["quit"])

    def test_close_during_record_analysis(self):
        self.start_batch()
        self.check_close()
        self.assertEqual(self.commands("stop"), ["stop"])
        self.assertEqual(self.commands("quit"), ["quit"])

    def test_cancel_close_keeps_live_updates_enabled(self):
        autosave = AutosaveSettings(enabled=True, directory=self.root, interrupted=True)
        self.game.new_game_from_settings({"autosave": autosave})
        self.assertTrue(self.refresh.isActive())
        delayed = QSignalSpy(self.refresh.timeout)
        with patch.object(self.window.file_actions.dialogs, "choose_exit", return_value="back") as choose:
            self.assertFalse(self.window.close())
        choose.assert_called_once()
        self.assertTrue(self.window.isVisible() and self.window.clock_timer.isActive())
        self.assertFalse(self.window._closing_window)
        self.assertTrue(self.refresh.isActive())
        self.wait(lambda: delayed.count() == 1)
        self.window.pause_match_action.trigger()
        self.assertTrue(self.game.can_resume_match() and self.refresh.isActive())
        self.wait(lambda: delayed.count() == 2)
        self.check_close()

    def test_cancel_record_discard_keeps_analysis_and_updates_then_allows_save(self):
        self.start_batch()
        self.window._set_status("解析中")
        self.assertTrue(self.refresh.isActive())
        with patch.object(self.window.file_actions.dialogs, "confirm", return_value=False) as confirm:
            self.assertFalse(self.window.close())
        confirm.assert_called_once()
        self.assertFalse(self.window._closing_window)
        self.assertTrue(self.refresh.isActive())
        self.assertEqual(self.window._replay.ply, 13)
        self.assertIs(self.batch.state, RecordAnalysisState.RUNNING)
        self.assertEqual(self.batch.analysis.processed_count, 1)
        panel = self.window.record_analysis_panel
        panel.stop_button.click()
        self.wait(panel.save_button.isEnabled)
        saved = self.root / "partial.analysis.json"
        with patch.object(self.window, "_choose_record_file", return_value=saved):
            panel.save_button.click()
        self.wait(lambda: saved.is_file() and not self.window._record_io.busy)
        original = saved.read_bytes()
        self.check_close()
        self.assertEqual(saved.read_bytes(), original)
