from dataclasses import replace
import json
from pathlib import Path
import os
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPointF, QSettings, Qt
from PySide6.QtGui import QFont, QFontDatabase, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from qt_test_support import capture_wdl_screenshot, destroy_widgets, run_events_for, wait_for_qt
from source.controller.analysis_controller import AnalysisEngine, AnalysisState
from source.controller.record_analysis_controller import RecordAnalysisState
from source.engine.ai_worker import AIWorker
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.usi_parser import EXPERIMENTAL_MODEL_ID, ExperimentalWDLSource, WinDrawLoss
from source.gui.main_window import MainWindow
from source.gui.record_analysis_graph import PlotMark
from source.gui.record_analysis_settings import RecordAnalysisSettingsDialog
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, PlacementOutputFormat, save_ki2
from source.kifu.record_analysis import (
    PositionAnalysis, PositionAnalysisStatus, PositionWinRate, RecordAnalysis, RecordAnalysisRange, RecordAnalysisScope,
    RecordEngineProfile,
)
from source.kifu.record_analysis_file import RecordAnalysisArchive, save_record_analysis
from test_analysis_controller import ENABLE_WDL, FIXTURE, MULTIPV
from test_analysis_gui import analysis_palette
from test_analysis_session import HISTORY, history_replay
from test_ki2_reader import standard_document
from test_placement_files import placement_capture
from test_record_analysis import between
from test_record_analysis_file import without_v2_fields, write_archive
from test_search_info_gui import FIXTURE as MATCH_ENGINE


class RecordAnalysisGuiTest(unittest.TestCase):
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
        self.app.setPalette(analysis_palette(os.environ.get("ROKU_ANALYSIS_TEST_THEME") == "dark"))
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="roku-record-gui-")))
        self.log = self.root / "batch.log"
        self.gate = self.root / "gate"
        self.evaluation = None
        self._create_window()

    def _create_window(self):
        self.window = MainWindow(kifu_settings=QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat))
        self.enterContext(patch.object(self.window.file_actions.dialogs, "confirm", return_value=True))
        self.window.resize(1150, 790)
        self.window.show()
        self.window.activateWindow()
        self.batch = self.window.record_analysis_controller
        self.addCleanup(self._close_current_window, self.window)

    def _close_current_window(self, window):
        if window is self.window and isValid(window):
            self.close_window()

    @property
    def panel(self):
        return self.window.record_analysis_panel

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=8), (self.batch.state, self.batch.error, self.commands()))

    def close_window(self):
        self.window.close()
        self.wait(lambda: not self.window.isVisible() and not self.batch.busy and not self.panel.busy
                  and not self.window.analysis_controller.busy)
        destroy_widgets(self.window, self.window.debug_window)

    def commands(self, prefix=""):
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [line for line in lines if line.startswith(prefix)]

    def engine(self, mode="normal", *, log=None):
        arguments = ("-u", str(FIXTURE), str(log or self.log), str(self.gate), mode, MULTIPV)
        if self.evaluation is not None:
            arguments += (str(self.evaluation),)
        return AnalysisEngine(sys._base_executable, arguments)

    def open_file(self, path):
        old = self.window._replay
        with patch.object(self.window.file_actions.dialogs, "choose_open", return_value=path):
            self.window.open_kifu_action.trigger()
        self.wait(lambda: self.window._replay is not None and self.window._replay is not old)
        return self.window._replay

    def v2(self, plies=16):
        path = self.root / "game.ki2"
        save_ki2(Ki2SavePlan(history_replay(games_plies=plies).prepared.source, path, Ki2OutputFormat.ENRICHED))
        return self.open_file(path)

    def start(self, mode="normal", *, bounds=None, search=AnalysisSearchSettings(), scope=None):
        self.window.replay_panel.analysis_button.click()
        self.assertTrue(self.panel.isVisible())
        self.window._record_options = self.engine(mode), search

        def apply(dialog):
            selected = RecordAnalysisScope.RANGE if bounds is not None else scope or RecordAnalysisScope.ALL
            dialog.scope.setCurrentIndex(dialog.scope.findData(selected.value))
            if bounds is not None:
                dialog.first.setValue(bounds[0])
                dialog.last.setValue(bounds[1])
            dialog._apply()
            self.assertIsNotNone(dialog.selection)

        with patch.object(RecordAnalysisSettingsDialog, "exec", apply):
            self.panel.start_button.click()
        self.assertIsNotNone(self.batch.analysis)

    def wait_complete(self):
        self.wait(lambda: self.batch.state is RecordAnalysisState.COMPLETE and not self.batch.busy)

    def select_graph(self, graph, ply):
        axis = graph._axis()
        point = QPointF(graph._x(axis, ply), axis.center().y())
        QTest.mouseClick(graph, Qt.MouseButton.LeftButton, pos=point.toPoint())

    def select_kifu(self, ply):
        moves = self.window.replay_panel.move_list
        row = next(row for row in range(moves.count()) if moves.replay_ply_at(row) == ply)
        item = moves.item(row)
        moves.scrollToItem(item)
        QTest.mouseClick(moves.viewport(), Qt.MouseButton.LeftButton, pos=moves.visualItemRect(item).center())

    def assert_visible_ply(self, ply):
        replay = self.window._replay
        self.assertEqual(replay.ply, ply)
        self.assertEqual(self.window.board_widget._board, replay.frame.board_for_display())
        self.assertEqual(self.window.board_widget.last_move, replay.last_move)
        self.assertEqual(self.panel.graph.selected, ply)
        self.assertEqual(self.panel.table.currentIndex().row(), ply)

    def file_operation(self, path, *, save):
        button = self.panel.save_button if save else self.panel.load_button
        self.assertTrue(button.isEnabled())
        with patch.object(self.window, "_choose_record_file", return_value=path):
            button.click()
        self.wait(lambda: not self.window._record_io.busy and self.window._record_load is None)

    def test_graph_reuses_static_drawing_and_invalidates_on_revision_and_resize(self):
        self.v2()
        self.start(bounds=(10, 14))
        self.wait_complete()
        graph = self.panel.graph
        with patch.object(graph, "_render", wraps=graph._render) as render:
            graph._pixmap = None
            first = graph.grab().toImage()
            self.window.seek_replay(12)
            second = graph.grab().toImage()
            self.assertNotEqual(first, second)
            self.assertEqual(render.call_count, 1)
            graph.fixed_limit = 1000
            graph.grab()
            self.assertEqual(render.call_count, 2)
            self.panel.graph_mode.setCurrentIndex(1)
            graph.grab()
            self.assertEqual(render.call_count, 3)
            self.window.resize(self.window.width() + 60, self.window.height())
            self.app.processEvents()
            graph.grab()
            self.assertGreaterEqual(render.call_count, 4)
        self.assert_visible_ply(12)
        self.assertTrue(graph.series.win_rate)

    def test_load_cancel_and_stale_completion_keep_current_analysis(self):
        self.v2()
        self.start(bounds=(10, 11))
        self.wait_complete()
        original = self.batch.analysis
        path = self.root / "result.analysis.json"
        self.file_operation(path, save=True)
        entered, release = Event(), Event()
        from source.gui import record_analysis_io
        load = record_analysis_io.load_record_analysis

        def delayed(*args, **kwargs):
            archive = load(*args, **kwargs)
            entered.set()
            release.wait(5)
            return archive

        with patch.object(record_analysis_io, "load_record_analysis", delayed), \
                patch.object(self.window, "_choose_record_file", return_value=path):
            self.panel.load_button.click()
            try:
                self.wait(entered.is_set)
                self.panel.cancel_io_button.click()
            finally:
                release.set()
            self.wait(lambda: not self.window._record_io.busy)
        self.assertIs(self.batch.analysis, original)
        self.assertIsNone(self.window._record_load)
        other = RecordAnalysis(history_replay(games_plies=32).prepared)
        stale = RecordAnalysisArchive(other, self.batch.archive_engine)
        self.window._record_file_finished("load", path, stale, None)
        self.assertIs(self.batch.analysis, original)
        self.assertIsNone(self.window._record_load)
        self.assertEqual(self.panel.progress.value(), 2)

    def test_graph_table_kifu_keys_and_expanded_view_share_the_same_position(self):
        self.v2()
        self.assertIsNone(self.window._record_analysis_panel)
        path = self.root / "game.ki2"
        original = path.read_bytes()
        self.start(bounds=(10, 14), search=AnalysisSearchSettings(AnalysisSearchMode.NODES, 250))
        self.wait_complete()
        self.assertEqual(self.commands("go "), ["go nodes 250"] * 5)
        self.assertEqual(self.panel.progress.value(), 5)
        self.assertEqual(self.panel.graph.series.placement_boundary, 12)
        self.assert_visible_ply(0)
        self.select_graph(self.panel.graph, 12)
        self.assert_visible_ply(12)
        self.assertIn("配置完了・対局0手", self.window.replay_panel.turn_label.text())
        self.select_kifu(13)
        self.assert_visible_ply(13)
        QTest.keyClick(self.window.replay_panel.move_list, Qt.Key.Key_Left)
        self.assert_visible_ply(12)
        self.window.replay_panel.last_button.click()
        self.assert_visible_ply(16)
        self.panel.tabs.setCurrentIndex(1)
        self.panel.table.scrollTo(self.panel.table_model.index(11, 0))
        index = self.panel.table_model.index(11, 0)
        QTest.mouseClick(self.panel.table.viewport(), Qt.MouseButton.LeftButton,
                         pos=self.panel.table.visualRect(index).center())
        self.assert_visible_ply(11)
        QTest.keyClick(self.panel.table, Qt.Key.Key_Right)
        self.assert_visible_ply(12)
        self.panel.tabs.setCurrentIndex(0)
        self.panel.expand_button.click()
        graph = self.panel._expanded_graph
        self.select_graph(graph, 14)
        self.assert_visible_ply(14)
        self.assertEqual(graph.selected, 14)
        QTest.keyClick(graph, Qt.Key.Key_Left)
        self.assert_visible_ply(13)
        self.assertEqual(path.read_bytes(), original)

    def test_wdl_gui_record_switch_select_expand_and_distinguish_gaps(self):
        self.v2()
        self.start("wdl_record", bounds=(10, 16))
        self.wait(lambda: self.batch.state is RecordAnalysisState.FAILED and not self.batch.busy)
        self.panel.graph_mode.setCurrentIndex(1)
        series = self.panel.graph.series
        self.assertTrue(series.win_rate)
        self.assertEqual(series.placement_boundary, 12)
        self.assertEqual(series.point_at(9).mark, PlotMark.EXCLUDED)
        self.assertEqual(series.point_at(13).mark, PlotMark.WDL_MISSING)
        self.assertEqual(series.point_at(14).mark, PlotMark.DECISIVE)
        self.assertEqual(series.point_at(15).mark, PlotMark.FAILED)
        self.assertEqual(series.point_at(16).mark, PlotMark.PENDING)
        self.assertEqual(series.point_at(12).value, 520)
        self.assertIn("配置完了・対局0手", series.point_at(12).label)
        self.assertNotEqual(series.point_at(11).source, series.point_at(12).source)
        self.select_graph(self.panel.graph, 12)
        self.assert_visible_ply(12)
        self.panel.expand_button.click()
        graph = self.panel._expanded_graph
        self.assertIs(graph.series, series)
        self.select_graph(graph, 14)
        self.assert_visible_ply(14)
        self.assertEqual(graph.selected, 14)
        self.panel._expanded_mode.setCurrentIndex(0)
        self.assertFalse(self.panel.graph.series.win_rate)
        self.assertEqual(self.panel.graph_mode.currentIndex(), 0)
        self.panel._expanded_mode.setCurrentIndex(1)
        self.panel._expanded.close()
        self.select_kifu(12)
        self.assert_visible_ply(12)
        capture_wdl_screenshot(self.window, "04-record-graph")
        self.panel.tabs.setCurrentIndex(1)
        self.assertIn("先手勝率 52.0%", self.panel.details.toPlainText())
        self.assertIn("fixture-demo.1", self.panel.details.toPlainText())
        self.panel.table.setCurrentIndex(self.panel.table_model.index(13, 0))
        self.assert_visible_ply(13)
        self.assertIn("先手勝率 —", self.panel.details.toPlainText())
        self.panel.resume_button.click()
        self.wait_complete()
        self.assertIs(self.panel.graph.series.point_at(15).mark, PlotMark.VALUE)
        self.assertNotEqual(self.panel.graph.series.point_at(12).source, self.panel.graph.series.point_at(15).source)

    def test_settings_apply_ranges_and_disable_unavailable_phases_for_both_old_and_partial(self):
        path = self.root / "partial.rrkifu"
        moves = history_replay().prepared.record.placement.moves
        save_ki2(Ki2SavePlan(placement_capture(moves[:3]), path, PlacementOutputFormat.JSON))
        replay = self.open_file(path)
        dialog = RecordAnalysisSettingsDialog(self.window, replay, self.engine(), AnalysisSearchSettings())
        self.addCleanup(dialog.deleteLater)
        battle = dialog.scope.findData(RecordAnalysisScope.BATTLE.value)
        self.assertFalse(dialog.scope.model().item(battle).isEnabled())
        self.assertEqual((dialog.value.value(), dialog.multipv.value()), (1000, 3))
        self.assertEqual(dialog.mode.findData(AnalysisSearchMode.INFINITE.value), -1)
        dialog.scope.setCurrentIndex(dialog.scope.findData(RecordAnalysisScope.RANGE.value))
        dialog.first.setValue(3)
        dialog.last.setValue(2)
        dialog._apply()
        self.assertIsNone(dialog.selection)
        self.start(scope=RecordAnalysisScope.PLACEMENT)
        self.wait_complete()
        self.select_graph(self.panel.graph, 3)
        self.assert_visible_ply(3)
        self.assertIsNone(self.panel.graph.series.placement_boundary)

        legacy = self.root / "old.ki2"
        legacy.write_bytes(standard_document(moves="▲６四歩 △１三歩").encode("cp932"))
        replay = self.open_file(legacy)
        self.assertFalse(self.panel.isVisible())
        dialog = RecordAnalysisSettingsDialog(self.window, replay, self.engine(), AnalysisSearchSettings())
        self.addCleanup(dialog.deleteLater)
        placement = dialog.scope.findData(RecordAnalysisScope.PLACEMENT.value)
        self.assertFalse(dialog.scope.model().item(placement).isEnabled())
        self.start(bounds=(0, 1))
        self.wait_complete()
        self.assertIn("配置順未記録", self.panel.graph.series.axis_label)
        self.assertTrue(self.commands("position")[-2].startswith("position sfen "))
        self.select_graph(self.panel.graph, 0)
        self.assert_visible_ply(0)

    def test_fixed_axis_mate_bounds_missing_and_japanese_pv(self):
        self.v2(18)
        self.start("record_graph")
        self.wait_complete()
        points = self.panel.graph.series.point_at
        self.assertEqual(points(11).mark, PlotMark.LOWER)
        self.assertEqual(points(12).value, 6200)
        self.assertEqual(points(15).mark, PlotMark.MISSING)
        self.assertIsNone(points(15).value)
        self.assertIsNone(self.batch.analysis.evaluation_change(14))
        self.assertEqual(points(16).mark, PlotMark.MATE_BLACK)
        self.assertEqual(points(17).mark, PlotMark.MATE_WHITE)
        self.assertTrue(points(17).bounded)
        self.panel.axis.setCurrentIndex(1)
        self.panel.expand_button.click()
        self.assertEqual(self.panel._expanded_graph.fixed_limit, 1000)
        self.panel._expanded_axis.setCurrentIndex(2)
        self.assertEqual(self.panel.graph.fixed_limit, 2000)
        self.assertEqual(points(12).value, 6200)
        self.assertFalse(self.panel._expanded_graph.grab().isNull())
        self.panel._expanded.close()
        self.select_graph(self.panel.graph, 12)
        self.panel.tabs.setCurrentIndex(1)
        self.wait(lambda: "▲６四歩" in self.panel.details.toPlainText())
        text = self.panel.details.toPlainText()
        self.assertIn("評価値を報告したPVの初手", text)
        self.assertIn("最終bestmove　対局　▲５四歩", text)
        self.assertIn("第2候補", text)
        self.assertIn("180 ms", text)
        self.assertIn("4,567", text)
        self.assertEqual(self.panel.table_model.index(12, 6).data(), "不一致")
        self.assertIn("cp", self.panel.table_model.index(12, 5).data())

    def test_compact_page_switch_during_analysis_preserves_engine_and_result(self):
        self.v2()
        self.start("record_stop_at_boundary", bounds=(11, 14))
        self.wait(lambda: len(self.commands("go ")) == 2)
        analysis = self.batch.analysis
        result = analysis.result(11)
        self.window.seek_replay(13)
        self.panel.graph_mode.setCurrentIndex(1)
        self.window.resize(640, 420)
        run_events_for(30)
        self.assertTrue(self.window.board_widget.isVisible())
        self.window.panel_button.click()
        self.assertTrue(self.panel.stop_button.isVisible())
        self.assert_visible_ply(13)
        self.window.page_button.click()
        self.select_kifu(12)
        self.window.panel_button.click()
        self.assert_visible_ply(12)
        self.assertTrue(self.panel.graph.series.win_rate)
        self.assertEqual(len(self.commands("go ")), 2)
        self.assertIs(self.batch.analysis, analysis)
        self.assertIs(analysis.result(11), result)
        self.panel.stop_button.click()
        self.wait(self.panel.resume_button.isEnabled)
        self.gate.touch()
        self.panel.resume_button.click()
        self.wait_complete()
        self.window.resize(1100, 620)
        run_events_for(30)
        self.assert_visible_ply(12)
        self.assertTrue(self.window.search_splitter.handle(1).isVisible())
        self.assertTrue(self.window.board_widget.isVisible())
        self.assertIs(self.batch.analysis, analysis)

    def test_stop_resume_and_study_switch_keep_committed_results_and_view(self):
        self.v2()
        self.start("record_stop_at_boundary", bounds=(11, 14))
        self.wait(lambda: len(self.commands("go ")) == 2)
        self.assert_visible_ply(0)
        self.select_kifu(13)
        self.assert_visible_ply(13)
        self.assertEqual(self.panel.graph.series.point_at(12).mark, PlotMark.PENDING)
        self.panel.stop_button.click()
        self.wait(lambda: self.panel.resume_button.isEnabled())
        self.panel.resume_button.click()
        self.wait(lambda: len(self.commands("go ")) == 3)
        committed = self.batch.analysis.result(11)
        self.assert_visible_ply(13)
        study_log = self.root / "study.log"
        with patch.object(self.window, "_choose_analysis_settings",
                          return_value=(self.engine(log=study_log), AnalysisSearchSettings())):
            self.panel.study_button.click()
        self.wait(lambda: self.window.analysis_controller.state is AnalysisState.COMPLETE)
        self.assertFalse(self.batch.busy)
        self.assertFalse(self.panel.isVisible())
        self.assertEqual(self.window._analysis.session.record_ply, 13)
        self.window.analysis_navigation.first_button.click()
        self.window.analysis_panel.close_button.click()
        self.wait(lambda: self.panel.isVisible() and self.window._analysis is None)
        self.assert_visible_ply(13)
        self.assertIs(self.batch.state, RecordAnalysisState.PAUSED)
        self.assertIs(self.batch.analysis.result(11), committed)
        run_events_for(25)
        self.assertEqual(len(self.commands("go ")), 3)
        self.gate.touch()
        self.panel.resume_button.click()
        self.wait_complete()
        self.assertEqual(self.batch.analysis.processed_count, 4)
        self.assertEqual(sum(line.endswith(HISTORY[10]) for line in self.commands("position")), 1)

    def test_failure_marks_its_position_and_graph_stays_usable_in_small_window(self):
        self.v2()
        self.start("record_crash_once", bounds=(11, 13), search=AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 2))
        self.wait(lambda: self.batch.state is RecordAnalysisState.FAILED and not self.batch.busy)
        self.assertIn("解析失敗 1", self.panel.summary.text())
        self.assertEqual(self.panel.graph.series.point_at(12).mark, PlotMark.FAILED)
        self.assertEqual(self.panel.graph.series.point_at(13).mark, PlotMark.PENDING)
        self.assertEqual(self.panel.graph.series.point_at(14).mark, PlotMark.EXCLUDED)
        self.window.resize(810, 535)
        self.window.page_button.click()
        self.assertTrue(self.window.replay_panel.move_list.isVisible())
        self.window.panel_button.click()
        self.wait(lambda: self.panel.graph._axis().height() > 0 and self.panel.isVisible())
        self.assertEqual(self.panel.width(), self.window.search_splitter.width())
        self.select_graph(self.panel.graph, 12)
        self.assert_visible_ply(12)
        self.panel.resume_button.click()
        self.wait_complete()
        self.assertEqual(self.commands("go "), ["go depth 2"] * 4)

    def test_close_window_reaps_running_battle_analysis_and_closes_enlarged_graph(self):
        self.v2()
        self.start("record_stop_at_boundary", scope=RecordAnalysisScope.BATTLE)
        self.wait(lambda: len(self.commands("go ")) == 1)
        self.assertEqual(self.batch.current_ply, 12)
        self.assertTrue(self.commands("position")[0].endswith(HISTORY[11]))
        self.panel.expand_button.click()
        self.assertTrue(self.panel._expanded.isVisible())
        self.window.close()
        self.wait(lambda: not self.window.isVisible() and not self.batch.busy)
        self.assertEqual(self.commands("stop"), ["stop"])
        self.assertEqual(self.commands("quit"), ["quit"])
        self.assertIsNone(self.panel._expanded)

    def test_replay_analysis_preserves_live_record_clock_result_and_live_graph(self):
        game = self.window.controller
        with patch("source.controller.game_controller.AIWorker", side_effect=lambda side, **kwargs: AIWorker(
            side, **kwargs, arguments=("-u", str(MATCH_ENGINE), "play", str(self.gate)),
        )):
            game.new_game_from_settings({
                "black_player": "AI", "white_player": "AI", "black_engine_path": sys._base_executable,
                "white_engine_path": sys._base_executable, "time_mode": "main_time", "main_time_min": 10,
                "show_game_result": False,
            })
            self.wait(self.window.replay_match_action.isEnabled)
        live = self.window.search_panel
        live.expand.setChecked(True)
        live.tabs.setCurrentIndex(1)
        self.window._refresh_search_panel()
        original, history = game.capture_match_record(), game.evaluation_history()
        clock, result = game.match_clock.snapshot_remaining(), game.game_result
        self.assertTrue(history.points)
        self.window.replay_match_action.trigger()
        self.wait(lambda: self.window._replay is not None)
        self.start(bounds=(0, 1))
        self.wait_complete()
        archive = self.root / "finished-match.analysis.json"
        self.file_operation(archive, save=True)
        self.file_operation(archive, save=False)
        self.assertFalse(live.isVisible())
        self.window.replay_panel.return_button.click()
        self.assertIsNone(self.window._replay)
        self.assertTrue(live.isVisible())
        self.wait(lambda: live.graph.canvas.data is not None)
        self.assertEqual(live.graph.canvas.data.history, history)
        self.assertEqual(game.capture_match_record(), original)
        self.assertEqual(game.match_clock.snapshot_remaining(), clock)
        self.assertIs(game.game_result, result)

    def test_completed_file_restores_graph_table_and_pv_in_a_fresh_window(self):
        self.v2(18)
        kifu = self.root / "game.ki2"
        original = kifu.read_bytes()
        self.start("record_graph")
        self.wait_complete()
        points = tuple(self.panel.graph.series.point_at(ply) for ply in (11, 12, 15, 16, 17, 18))
        rows = self.batch.analysis.saved_results()
        archive = self.root / "complete.analysis.json"
        self.file_operation(archive, save=True)
        self.assertIn("保存済み", self.panel.archive_status.text())
        self.close_window()
        self._create_window()
        self.open_file(kifu)
        self.window.replay_panel.analysis_button.click()
        self.file_operation(archive, save=False)
        self.assertIs(self.batch.state, RecordAnalysisState.COMPLETE)
        self.assertFalse(self.batch.busy)
        self.assertEqual(self.batch.analysis.saved_results(), rows)
        self.assertEqual(tuple(self.panel.graph.series.point_at(ply) for ply in (11, 12, 15, 16, 17, 18)), points)
        self.select_graph(self.panel.graph, 12)
        self.assert_visible_ply(12)
        self.panel.tabs.setCurrentIndex(1)
        self.wait(lambda: "▲６四歩" in self.panel.details.toPlainText())
        self.assertIn("第2候補", self.panel.details.toPlainText())
        self.assertEqual(kifu.read_bytes(), original)

    def test_partial_restart_requires_matching_executable_evaluation_and_conditions(self):
        self.evaluation = self.root / "nn.bin"
        self.evaluation.write_bytes(b"original evaluation")
        self.v2()
        self.start("record_stop_at_boundary", bounds=(11, 14))
        self.wait(lambda: len(self.commands("go ")) == 2)
        self.panel.stop_button.click()
        self.wait(self.panel.save_button.isEnabled)
        archived = self.root / "partial.analysis.json"
        self.file_operation(archived, save=True)
        initial = self.batch.analysis.result(11)
        engine = self.engine("record_stop_at_boundary")

        self.close_window()
        self._create_window()
        self.open_file(self.root / "game.ki2")
        self.window.replay_panel.analysis_button.click()
        self.file_operation(archived, save=False)
        self.assertTrue(self.batch.needs_engine_choice)
        self.assertIn("閲覧専用", self.panel.archive_status.text())
        self.assertEqual(self.batch.current_ply, 12)
        self.assertEqual(len(self.commands("go ")), 2)
        self.assertFalse(self.batch.resume(engine, settings=AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 5)))

        other = self.root / "other.exe"
        other.write_bytes(b"different program")
        with patch.object(self.window, "_choose_record_resume_engine", return_value=AnalysisEngine(str(other), engine.arguments)):
            self.panel.resume_button.click()
        self.wait(lambda: self.batch.state is RecordAnalysisState.FAILED and not self.batch.busy)
        self.assertIn("実行ファイル", self.batch.error)
        self.assertTrue(self.batch.needs_engine_choice)
        self.assertEqual(len(self.commands("go ")), 2)

        self.evaluation.write_bytes(b"another evaluation")
        with patch.object(self.window, "_choose_record_resume_engine", return_value=engine):
            self.panel.resume_button.click()
        self.wait(lambda: self.batch.state is RecordAnalysisState.FAILED and not self.batch.busy)
        self.assertIn("評価ファイル", self.batch.error)
        self.assertEqual(self.batch.analysis.result(11), initial)
        self.assertIn("保存済み", self.panel.archive_status.text())
        self.assertEqual(len(self.commands("go ")), 2)

        self.evaluation.write_bytes(b"original evaluation")
        self.gate.touch()
        with patch.object(self.window, "_choose_record_resume_engine", return_value=engine):
            self.panel.resume_button.click()
        self.wait_complete()
        self.assertEqual(self.batch.analysis.result(11), initial)
        self.assertEqual(self.batch.analysis.processed_count, 4)
        self.assertEqual(len(self.commands("go ")), 5)
        self.assertEqual(sum(line.endswith(HISTORY[10]) for line in self.commands("position")), 1)
        self.assertIn("未保存", self.panel.archive_status.text())

    def test_wdl_json_gui_restores_partial_results_and_keeps_restarted_sources_separate(self):
        self.v2()
        self.start("wdl_archive", bounds=(10, 15))
        self.wait(lambda: len(self.commands("go ")) == 4)
        self.panel.stop_button.click()
        self.wait(self.panel.save_button.isEnabled)
        self.assertIs(self.batch.state, RecordAnalysisState.PAUSED)
        original = self.batch.analysis.result(12)
        path = self.root / "wdl-partial.analysis.json"
        self.file_operation(path, save=True)
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["version"], 2)
        self.assertTrue(saved["analysis"]["engine"]["wdl_enabled"])

        self.close_window()
        self._create_window()
        self.open_file(self.root / "game.ki2")
        self.window.replay_panel.analysis_button.click()
        self.file_operation(path, save=False)
        self.assertTrue(self.batch.needs_engine_choice)
        self.assertEqual(self.batch.current_ply, 13)
        self.assertEqual(self.batch.analysis.result(12), original)
        self.assertEqual(len(self.commands("go ")), 4)
        self.panel.graph_mode.setCurrentIndex(1)
        self.select_graph(self.panel.graph, 12)
        self.assert_visible_ply(12)
        self.assertEqual(self.panel.graph.series.point_at(12).value, 520)
        self.assertEqual(self.panel.graph.series.point_at(13).mark, PlotMark.PENDING)
        capture_wdl_screenshot(self.window, "01-json-v2-reloaded-graph")
        self.panel.tabs.setCurrentIndex(1)
        self.wait(lambda: "引き分け確率 100.0%" in self.panel.details.toPlainText()
                  and "▲６四歩" in self.panel.details.toPlainText())
        self.assertIn("fixture-candidate.1", self.panel.details.toPlainText())
        self.assertIn("起動ID " + original.win_rate.engine.run_id[:8], self.panel.details.toPlainText())
        self.assertEqual(self.panel.table_model.data(self.panel.table_model.index(12, 7)), "52.0%")
        if os.environ.get("ROKU_WDL_SCREENSHOT_DIR"):
            self.window.search_splitter.setSizes([370, 385])
            self.panel.table.parentWidget().setSizes([560, 440])
        capture_wdl_screenshot(self.window, "02-json-v2-reloaded-candidates")

        with patch.object(self.window, "_choose_record_resume_engine", return_value=self.engine("wdl_archive")):
            self.panel.resume_button.click()
        self.wait_complete()
        result = self.batch.analysis
        self.assertEqual(result.result(12), original)
        new = result.result(13).win_rate
        self.assertEqual(new.wdl.model_id, original.win_rate.wdl.model_id)
        self.assertEqual(new.engine.generation, original.win_rate.engine.generation)
        self.assertNotEqual(new.engine.run_id, original.win_rate.engine.run_id)
        self.assertNotEqual(self.panel.graph.series.point_at(12).source, self.panel.graph.series.point_at(13).source)
        self.assertEqual(self.panel.graph.series.point_at(14).mark, PlotMark.DECISIVE)
        self.assertEqual(self.panel.graph.series.point_at(15).mark, PlotMark.WDL_MISSING)
        self.assertEqual(self.commands().count(ENABLE_WDL), 2)
        complete = self.root / "wdl-complete.analysis.json"
        self.file_operation(complete, save=True)
        rows = result.saved_results()
        self.file_operation(complete, save=False)
        self.assertIs(self.batch.state, RecordAnalysisState.COMPLETE)
        self.assertEqual(self.batch.analysis.saved_results(), rows)
        self.assertEqual(len(self.commands("go ")), 7)

        invalid = self.root / "broken-wdl.analysis.json"
        document = json.loads(complete.read_bytes())
        document["analysis"]["positions"][0]["candidates"][0]["wdl"]["version"] = "v99"
        write_archive(invalid, document)
        current = self.batch.analysis
        with patch.object(self.window, "_record_file_error") as error:
            self.file_operation(invalid, save=False)
            error.assert_called_once()
        self.assertIs(self.batch.analysis, current)
        self.assertEqual(self.panel.graph.series.point_at(12).value, 520)

    def test_v1_json_gui_resume_preserves_legacy_wdl_off_with_a_capable_engine(self):
        self.v2()
        self.start("wdl_archive", bounds=(11, 13))
        self.wait(lambda: len(self.commands("go ")) == 3)
        self.panel.stop_button.click()
        self.wait(self.panel.save_button.isEnabled)
        modern = self.root / "original-v2.analysis.json"
        self.file_operation(modern, save=True)
        legacy = self.root / "original-v1.analysis.json"
        write_archive(legacy, without_v2_fields(json.loads(modern.read_bytes())))
        self.file_operation(legacy, save=False)
        self.panel.graph_mode.setCurrentIndex(1)
        self.assertEqual(self.panel.graph.series.point_at(12).mark, PlotMark.WDL_MISSING)
        self.assertEqual(self.batch.analysis.result(12).score.value, 112)
        with patch.object(self.window, "_choose_record_resume_engine", return_value=self.engine("wdl_archive")):
            self.panel.resume_button.click()
        self.wait_complete()
        self.assertEqual(self.commands().count(ENABLE_WDL), 1)
        self.assertIs(self.batch.archive_engine.wdl_enabled, False)
        self.assertIsNone(self.batch.analysis.result(13).win_rate)
        self.assertEqual(self.batch.analysis.result(13).score.value, -113)

    def test_v2_json_gui_resume_rejects_unavailable_saved_wdl_before_search(self):
        self.v2()
        self.start("record_stop_at_boundary", bounds=(11, 13))
        self.wait(lambda: len(self.commands("go ")) == 2)
        self.panel.stop_button.click()
        self.wait(self.panel.save_button.isEnabled)
        path = self.root / "without-wdl.analysis.json"
        self.file_operation(path, save=True)
        document = json.loads(path.read_bytes())
        document["analysis"]["engine"]["wdl_enabled"] = True
        write_archive(path, document)
        self.file_operation(path, save=False)
        original = self.batch.analysis.saved_results()
        with patch.object(self.window, "_choose_record_resume_engine",
                          return_value=self.engine("record_stop_at_boundary")):
            self.panel.resume_button.click()
        self.wait(lambda: self.batch.state is RecordAnalysisState.FAILED and not self.batch.busy)
        self.assertIn("WDLの有効化状態", self.batch.error)
        self.assertEqual(self.batch.analysis.saved_results(), original)
        self.assertEqual(len(self.commands("go ")), 2)
        self.assertTrue(self.batch.needs_engine_choice)

    def test_experimental_gui_json_roundtrip_and_explicit_consent_to_normal_resume(self):
        self.v2()
        self.start("wdl", bounds=(4, 4))
        self.wait_complete()
        model = self.batch.analysis
        result = model.result(4)
        candidate = result.candidates[0]
        source = ExperimentalWDLSource("e" * 64, "検証用の参考値。正式な精度は未確認です。")
        estimate = PositionWinRate(result.win_rate.engine,
                                   WinDrawLoss("v1", EXPERIMENTAL_MODEL_ID, "placement", 530, 100, 370, source),
                                   result.win_rate.pv_first, candidate.progress.depth)
        candidate = replace(candidate, progress=replace(candidate.progress, nodes=12_000), win_rate=estimate)
        archived = RecordAnalysis(model.prepared, between(4, 6), model.settings)
        archived.store_result(4, replace(result, candidates=(candidate, *result.candidates[1:])))
        path = self.root / "experimental.analysis.json"
        save_record_analysis(path, RecordAnalysisArchive(archived, self.batch.archive_engine), None)

        previous_go = self.commands("go ")
        self.file_operation(path, save=False)
        self.assertEqual(self.commands("go "), previous_go)
        self.panel.graph_mode.setCurrentIndex(1)
        self.select_graph(self.panel.graph, 4)
        point = self.panel.graph.series.point_at(4)
        self.assertIs(point.mark, PlotMark.EXPERIMENTAL)
        self.assertIn("試験的推定", point.label)
        self.assertIn(source.accuracy, point.label)
        self.assertEqual(self.panel.table_model.data(self.panel.table_model.index(4, 7)), "参考 53.0%")
        roundtrip = self.root / "experimental-copy.analysis.json"
        self.file_operation(roundtrip, save=True)
        self.assertEqual(json.loads(roundtrip.read_bytes()), json.loads(path.read_bytes()))
        with patch.object(self.window.file_actions.dialogs, "confirm", return_value=False) as confirm, \
                patch.object(self.window, "_choose_record_resume_engine") as choose:
            self.panel.resume_button.click()
            confirm.assert_called_once()
            choose.assert_not_called()
        self.assertEqual(self.commands("go "), previous_go)
        with patch.object(self.window, "_choose_record_resume_engine", return_value=self.engine("wdl")):
            self.panel.resume_button.click()
        self.wait_complete()
        self.assertEqual(self.batch.analysis.result(4).win_rate, estimate)
        self.assertIsNone(self.batch.analysis.result(5).win_rate.wdl.experimental)
        self.assertFalse(any("RokuRokuAllowExperimentalWDL" in cmd for cmd in self.commands()))

    def test_view_only_archive_and_failed_read_keep_current_results(self):
        self.v2()
        self.start(bounds=(11, 14))
        self.wait_complete()
        current = self.batch.analysis
        invalid = self.root / "invalid.json"
        invalid.write_text("{", encoding="utf-8")
        with patch.object(self.window, "_record_file_error") as error:
            self.file_operation(invalid, save=False)
            error.assert_called_once()
        self.assertIs(self.batch.analysis, current)
        self.assertIn("未保存", self.panel.archive_status.text())

        path = self.root / "view-only.analysis.json"
        partial = RecordAnalysis(current.prepared, RecordAnalysisRange())
        partial.store_result(11, current.result(11))
        profile = RecordEngineProfile("missing.exe", None, None, None)
        save_record_analysis(path, RecordAnalysisArchive(partial, profile), None)
        with patch.object(self.window.file_actions.dialogs, "confirm", return_value=False) as confirm:
            self.file_operation(path, save=False)
            confirm.assert_called_once()
        self.assertIs(self.batch.analysis, current)
        self.file_operation(path, save=False)
        self.assertIsNot(self.batch.analysis, current)
        self.assertFalse(self.panel.resume_button.isEnabled())
        self.assertIn("閲覧専用", self.panel.archive_status.text())
        self.assertEqual(self.batch.analysis.result(11), current.result(11))
        self.assertIs(self.batch.analysis.result(0).status, PositionAnalysisStatus.PENDING)

    def test_restored_retry_skips_committed_positions_after_a_gap(self):
        self.v2()
        self.start(bounds=(11, 13))
        self.wait_complete()
        source = self.batch.analysis
        sealed = source.result(12)
        partial = RecordAnalysis(source.prepared, between(11, 13), source.settings)
        partial.store_result(11, PositionAnalysis(PositionAnalysisStatus.FAILED, reason="応答期限切れ"))
        partial.store_result(12, sealed)
        path = self.root / "with-gap.analysis.json"
        save_record_analysis(path, RecordAnalysisArchive(partial, self.batch.archive_engine), None)
        self.file_operation(path, save=False)
        self.assertEqual(self.batch.current_ply, 11)
        self.assertEqual(self.batch.analysis.result(12), sealed)
        with patch.object(self.window, "_choose_record_resume_engine", return_value=self.engine()):
            self.panel.resume_button.click()
        self.wait_complete()
        self.assertEqual(len(self.commands("go ")), 5)
        self.assertEqual(sum(line.endswith(HISTORY[11]) for line in self.commands("position")), 1)
        self.assertEqual(self.batch.analysis.result(12), sealed)
        self.assertIs(self.batch.analysis.result(11).status, PositionAnalysisStatus.COMPLETE)

    def test_save_error_cancel_and_discard_confirmation_keep_existing_file_and_results(self):
        self.v2()
        self.start(bounds=(10, 11))
        self.wait_complete()
        path = self.root / "existing.analysis.json"
        path.write_bytes(b"existing")
        original = self.batch.analysis
        with patch("source.kifu.record_analysis_file.os.replace", side_effect=OSError("save failed")), \
                patch.object(self.window, "_record_file_error") as error:
            self.file_operation(path, save=True)
            error.assert_called_once()
        self.assertEqual(path.read_bytes(), b"existing")
        self.assertIs(self.batch.analysis, original)
        with patch.object(self.window, "_choose_record_file", return_value=None):
            self.panel.save_button.click()
        self.assertEqual(path.read_bytes(), b"existing")
        writing, release = Event(), Event()
        flush = os.fsync

        def wait_to_publish(descriptor):
            flush(descriptor)
            writing.set()
            release.wait(5)

        with patch("source.kifu.record_analysis_file.os.fsync", side_effect=wait_to_publish), \
                patch.object(self.window, "_choose_record_file", return_value=path):
            self.panel.save_button.click()
            try:
                self.wait(writing.is_set)
                self.panel.cancel_io_button.click()
            finally:
                release.set()
            self.wait(lambda: not self.window._record_io.busy)
        self.assertEqual(path.read_bytes(), b"existing")
        with patch.object(self.window.file_actions.dialogs, "confirm", return_value=False) as confirm:
            self.panel.close_button.click()
            self.assertTrue(self.panel.isVisible())
            self.window.replay_panel.return_button.click()
            self.assertIsNotNone(self.window._replay)
            self.window.close()
            self.assertTrue(self.window.isVisible())
            self.assertEqual(confirm.call_count, 3)
        self.file_operation(path, save=True)
        with patch.object(self.window.file_actions.dialogs, "confirm") as confirm:
            self.panel.close_button.click()
            confirm.assert_not_called()
        self.assertFalse(self.panel.isVisible())
