from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import QFont, QFontDatabase, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from qt_test_support import capture_wdl_screenshot, destroy_widgets, run_events_for, wait_for_qt
from source.controller.end_settings import Adjudication
from source.controller.match_controller import GameState
from source.controller.match_search_info import (
    EvaluationHistory, EvaluationPoint, MatchSearchResult, MatchSearchSnapshot, SearchStatus, SeatSearchInfo,
    WinRateHistory, WinRatePoint,
)
from source.controller.rematch import RematchRequest
from source.core.position import Position
from source.engine.ai_worker import AIWorker
from source.engine.search_info import (
    CentipawnScore, MateScore, SearchContext, SearchEngine, SearchInfoAccumulator, SearchPosition, SearchUpdate,
)
from source.engine.usi_parser import RawSearchScore, ScoreBound, ScoreKind, USIIdentity, USIParser, WinDrawLoss, move_from_usi
from source.gui.board_geometry import GROUP_HEIGHT, GROUP_WIDTH, fit_transform, group_rects
from source.gui.evaluation_graph import EvaluationGraph, EvaluationGraphData, WinRateGraphData, WinRatePerspective
from source.gui.main_window import MainWindow
from source.gui.search_info_panel import SearchInfoPanel
from source.kifu.pv import PrincipalVariation, format_principal_variation
from test_analysis_gui import analysis_palette
from test_engine_communication import PYTHON


FIXTURE = Path(__file__).parent / "fixtures" / "search_info_engine.py"


class SearchInfoGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = TemporaryDirectory(prefix="roku-search-info-gui-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release = self.root / "release"
        self.window = MainWindow(kifu_settings=QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat))
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.panel = self.window.search_panel
        self.action = self.window.search_info_action
        self.modes = {}
        self.window.show()
        self.addCleanup(self.close)
        factory = patch("source.controller.game_controller.AIWorker", self.worker)
        factory.start()
        self.addCleanup(factory.stop)

    def worker(self, side, **kwargs):
        return AIWorker(side, **kwargs, arguments=("-u", str(FIXTURE), self.modes[side], str(self.release)))

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=6), "Qt processing deadline expired")

    def close(self):
        self.release.touch()
        self.window.close()
        self.wait(lambda: not self.window.isVisible() and not self.game._engines and not self.panel.busy)
        self.assertFalse(self.window._search_timer.isActive())
        destroy_widgets(self.window, self.window.debug_window)

    def start(self, black=None, white=None, **settings):
        self.modes = {"black": black, "white": white}
        self.game.new_game_from_settings({
            "black_player": "AI" if black else "Human", "white_player": "AI" if white else "Human",
            "black_engine_path": PYTHON, "white_engine_path": PYTHON, "show_game_result": False, **settings,
        })

    def show_graph(self):
        if not self.panel.expand.isChecked():
            self.panel.expand.click()
        self.panel.tabs.setCurrentIndex(1)

    def wdl_theme(self):
        self.addCleanup(self.app.setPalette, QPalette(self.app.palette()))
        self.app.setPalette(analysis_palette(os.environ.get("ROKU_ANALYSIS_TEST_THEME") == "dark"))
        font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/meiryo.ttc"
        if font.is_file() and (font_id := QFontDatabase.addApplicationFont(str(font))) >= 0:
            self.addCleanup(QFontDatabase.removeApplicationFont, font_id)
            self.addCleanup(self.app.setFont, QFont(self.app.font()))
            self.app.setFont(QFont("Meiryo UI", 9))
        self.window.resize(1140, 780)

    def test_wdl_gui_live_switch_details_boundaries_and_finished_match(self):
        self.wdl_theme()
        self.start("wdl_display", "wdl_display")
        self.wait(lambda: self.match.is_ended() and not self.game._engines)
        self.panel.expand.setChecked(True)
        self.wait(lambda: "探索判定｜" in self.panel.info_texts["black"].toPlainText()
                  and "【対局】" in self.panel.info_texts["black"].toPlainText())
        self.assertIn("decisive-v1", self.panel.summaries["black"].toolTip())
        self.assertIn("引き分け確率", self.panel.info_texts["white"].toPlainText())
        if os.environ.get("ROKU_WDL_SCREENSHOT_DIR"):
            self.window.search_splitter.setSizes([420, 300])
        capture_wdl_screenshot(self.window, "01-live-panel")

        self.show_graph()
        self.assertIsInstance(self.panel.graph.canvas.data, EvaluationGraphData)
        self.panel.graph_mode.setCurrentIndex(1)
        data = self.panel.graph.canvas.data
        self.assertIsInstance(data, WinRateGraphData)
        points = {point.ply: point for point in data.history.points}
        self.assertEqual((points[0].wdl.win, points[1].wdl.win), (470, 370))
        self.assertEqual((points[11].wdl.phase, points[12].wdl.phase), ("placement", "match"))
        self.assertEqual(data.placement_boundary, 12)
        self.assertIn("12手確定＝配置完了・対局0手", self.panel.graph.range.text())
        self.assertTrue(points[2].follows(points[0]))
        self.assertNotIn(4, points)
        self.assertFalse(points[6].follows(points[2]))
        self.assertFalse(points[12].follows(points[10]))
        self.assertFalse(points[20].follows(points[18]))
        next_engine = replace(points[2].context.engine, generation=points[2].context.engine.generation + 1)
        restarted = replace(points[2], context=replace(points[2].context, engine=next_engine))
        self.assertFalse(restarted.follows(points[0]))
        self.assertTrue(points[42].wdl.is_decisive)
        self.assertEqual(self.game.evaluation_history().points[0].ply, 1)

        self.panel.enlarge.click()
        expanded = self.panel._expanded_graph
        self.assertIs(expanded.canvas.data, data)
        expanded.canvas.grab()
        location = next(location for location, point in expanded.canvas._hits if point.ply == 12)
        QTest.mouseClick(expanded.canvas, Qt.MouseButton.LeftButton, pos=location.toPoint())
        self.assertIn("配置完了・対局0手", expanded.details.text())
        self.assertIn("先手勝率 59.0%", expanded.details.text())
        self.assertIn("引き分け確率 10.0%", expanded.details.text())
        self.assertIn("後手勝率 31.0%", expanded.details.text())
        self.assertIn("起動世代", expanded.details.text())
        capture_wdl_screenshot(self.panel._dialog, "02-live-graph")
        self.panel._expanded_mode.setCurrentIndex(0)
        self.assertIsInstance(expanded.canvas.data, EvaluationGraphData)
        self.assertEqual(self.panel.graph_mode.currentIndex(), 0)
        self.panel._dialog.close()
        self.window.resize(830, 525)
        self.panel.graph_mode.setCurrentIndex(1)
        self.assertFalse(self.window.grab().isNull())
        self.assertGreater(self.window.board_widget.width(), 250)

    def test_wdl_gui_live_pause_resume_and_undo_clear_active_estimate(self):
        self.wdl_theme()
        self.start("wdl_pause")
        self.wait(lambda: self.match.state is GameState.WAIT_AI and self.action.isEnabled())
        self.action.trigger()
        self.panel.expand.setChecked(True)
        self.wait(lambda: "先手勝率 65.0%" in self.panel.info_texts["black"].toPlainText())
        self.assertTrue(self.game.pause_match())
        self.wait(lambda: self.match.state is GameState.PAUSED)
        self.assertTrue(self.game.resume_match())
        self.wait(lambda: "先手勝率 —" in self.panel.info_texts["black"].toPlainText())
        self.release.touch()
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertEqual(self.game.win_rate_history().points, ())
        self.show_graph()
        self.panel.graph_mode.setCurrentIndex(1)
        self.game.undo_move()
        self.assertEqual(self.game.win_rate_history().points, ())

    def test_wdl_gui_match_perspectives_share_history_and_keep_the_selected_search(self):
        self.wdl_theme()
        self.start("wdl_display", "wdl_display")
        self.wait(lambda: self.match.is_ended() and not self.game._engines)
        self.show_graph()
        control = self.panel.graph_mode
        self.assertEqual([control.itemText(i) for i in range(control.count())],
                         ["評価値（先手基準）", "推定勝率（先手基準）", "推定勝率（各AI自身）"])
        self.assertEqual(control.currentIndex(), 0)
        control.setCurrentIndex(1)
        self.panel.enlarge.click()
        expanded = self.panel._expanded_graph
        data = expanded.canvas.data
        self.assertIs(data, self.panel.graph.canvas.data)
        expanded.canvas.grab()
        old_location, white = next(pair for pair in expanded.canvas._hits if pair[1].ply == 1)
        QTest.mouseClick(expanded.canvas, Qt.MouseButton.LeftButton, pos=old_location.toPoint())
        self.assertIn("グラフの値　先手の勝率 37.0%", expanded.details.text())
        with patch.object(self.game, "win_rate_history", wraps=self.game.win_rate_history) as history:
            control.setCurrentIndex(2)
            history.assert_not_called()
        self.assertEqual(self.panel._expanded_mode.currentIndex(), 2)
        self.assertIs(expanded.canvas.data.history, data.history)
        self.assertIs(expanded.canvas.data, self.panel.graph.canvas.data)
        self.assertIs(self.panel.graph.canvas.selected_point, white)
        self.assertIn("グラフの値　後手AI自身の勝率 53.0%", expanded.details.text())
        self.assertIn("引き分け確率 10.0%", expanded.details.text())
        self.assertIn("配置1手確定", expanded.details.text())
        expanded.canvas.grab()
        new_location = next(location for location, point in expanded.canvas._hits if point is white)
        self.assertEqual(old_location.x(), new_location.x())
        self.assertLess(new_location.y(), old_location.y())
        self.assertNotIn(4, [point.ply for _, point in expanded.canvas._hits])

        self.panel._expanded_mode.setCurrentIndex(0)
        self.assertEqual(control.currentIndex(), 0)
        self.assertIsInstance(expanded.canvas.data, EvaluationGraphData)
        self.assertIs(expanded.canvas.selected_point.context, white.context)
        self.assertEqual(expanded.canvas.selected_point.ply, 2)
        control.setCurrentIndex(1)
        self.assertIs(expanded.canvas.selected_point, white)
        self.assertIn("グラフの値　先手の勝率 37.0%", expanded.details.text())

    def test_defaults_and_hidden_or_collapsed_panels_skip_expensive_work(self):
        self.assertFalse(self.action.isEnabled())
        self.start("play")
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertTrue(self.action.isEnabled())
        self.assertFalse(self.panel.isVisible())
        with patch("source.gui.search_info_panel.format_principal_variation") as convert:
            with patch.object(self.game, "evaluation_history", wraps=self.game.evaluation_history) as history:
                self.window._refresh_search_panel()
                self.action.trigger()
                self.wait(lambda: self.panel.isVisible() and "前回" in self.panel.summaries["black"].text())
                self.assertFalse(self.panel.expand.isChecked())
                convert.assert_not_called()
                history.assert_not_called()
        self.panel.expand.click()
        self.wait(lambda: "【配置】▲１六桂" in self.panel.info_texts["black"].toPlainText())
        self.assertIn("info depth 6", self.panel.info_texts["black"].toPlainText())
        self.action.trigger()
        self.assertFalse(self.window._search_timer.isActive())

    def test_state_labels_pause_resume_and_final_result(self):
        self.start("pause", "pause")
        self.wait(lambda: "探索中" in self.panel.summaries["black"].text()
                  and "+111 cp" in self.panel.summaries["black"].text())
        self.assertTrue(self.action.isChecked())
        self.assertFalse(self.panel.expand.isChecked())
        self.assertTrue(self.game.pause_match())
        self.wait(lambda: "探索中断" in self.panel.summaries["black"].text())
        self.assertTrue(self.game.resume_match())
        self.wait(lambda: "探索中" in self.panel.summaries["black"].text())
        self.release.touch()
        self.wait(lambda: "+222 cp" in self.panel.summaries["black"].text()
                  and "前回" in self.panel.summaries["black"].text())

    def test_small_and_expanded_graph_share_data_and_undo_drops_points(self):
        self.start(white="play")
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertTrue(self.game.submit_human_move(move_from_usi("N*1f")))
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.action.trigger()
        self.show_graph()
        self.panel.enlarge.click()
        self.wait(lambda: self.panel._expanded_graph.canvas.data is not None)
        graph = self.panel._expanded_graph
        data = graph.canvas.data
        self.assertIs(data, self.panel.graph.canvas.data)
        self.assertEqual(data.ai_seats, ("white",))
        self.assertEqual([point.ply for point in data.history.points], [2])
        graph.canvas.grab()
        position, point = graph.canvas._hits[0]
        QTest.mouseClick(graph.canvas, Qt.MouseButton.LeftButton, pos=position.toPoint())
        self.assertIn("通算2手目", graph.details.text())
        self.assertIn("探索開始局面", graph.details.text())
        self.assertIn("下限" if point.black_score.bound is ScoreBound.LOWER else "上限", graph.details.text())
        self.window._refresh_search_panel()
        self.assertIs(graph.canvas.data, data)
        self.game.undo_move()
        self.wait(lambda: graph.canvas.data.history.points == ())
        self.assertIs(graph.canvas.data, self.panel.graph.canvas.data)
        self.assertNotIn("通算2手目", graph.details.text())

    def test_finished_history_replay_and_side_swap_visibility(self):
        self.start("play", "play")
        replay_action = self.window.replay_match_action
        self.wait(lambda: self.match.is_ended()
                  and self.game.replay_unavailable(current_match=True) is None
                  and replay_action.isEnabled())
        board = self.game.position.get_board()
        moves = self.game.position.get_move_history()
        chess_row_count = self.window.move_list_widget.count()
        clock_text = self.game.get_clock_display_text()
        self.wait(lambda: self.window.clock_label.text() == clock_text)

        self.show_graph()
        self.assertEqual(len(self.panel.graph.canvas.data.history.points), 44)
        self.assertIn("配置は12手まで", self.panel.graph.range.text())
        self.panel.enlarge.click()
        self.assertTrue(self.panel._dialog.isVisible())
        replay_action.trigger()
        self.assertIsNotNone(self.window._replay_request)
        self.wait(lambda: self.window._replay is not None)
        self.assertEqual(self.window._replay.ply, len(moves))
        self.assertFalse(self.action.isEnabled())
        self.assertFalse(self.panel.isVisible())
        self.assertFalse(self.panel._dialog.isVisible())
        self.window.seek_replay(0)
        self.window.leave_replay()
        self.assertEqual(self.window.board_widget._board, board)
        self.assertEqual(self.game.position.get_move_history(), moves)
        self.assertEqual(self.window.move_list_widget.count(), chess_row_count)
        self.assertEqual(self.game.get_clock_display_text(), clock_text)
        self.assertEqual(self.window.clock_label.text(), clock_text)
        self.assertTrue(self.action.isChecked())
        self.assertTrue(self.panel.isVisible())
        old = self.match.match_id
        self.game._start_rematch(RematchRequest(self.game._series_id, old, Adjudication.SWAP))
        self.assertNotEqual(self.match.match_id, old)
        self.assertFalse(self.panel.expand.isChecked())
        self.assertIsNone(self.panel.graph.canvas.data)
        self.wait(lambda: self.match.is_ended() and not self.game._engines)
        self.show_graph()
        self.assertNotEqual(self.panel.graph.canvas.data.history.match_id, old)

    def test_compact_pages_keep_graph_selection_and_expanded_window(self):
        self.start("wdl_display", "wdl_display")
        self.wait(lambda: self.match.is_ended() and not self.game._engines)
        self.show_graph()
        self.panel.graph_mode.setCurrentIndex(2)
        self.panel.enlarge.click()
        graph = self.panel._expanded_graph
        graph.canvas.grab()
        location, point = graph.canvas._hits[2]
        QTest.mouseClick(graph.canvas, Qt.MouseButton.LeftButton, pos=location.toPoint())
        self.window.resize(640, 420)
        run_events_for(50)
        self.assertTrue(self.panel._dialog.isVisible())
        self.assertTrue(self.window.board_widget.isVisible())
        self.assertTrue(self.action.isChecked())
        self.window.panel_button.click()
        self.assertTrue(self.panel.isVisible())
        self.assertEqual(self.panel.graph_mode.currentIndex(), 2)
        self.assertIs(self.panel.graph.canvas.selected_point, point)
        self.window.panel_button.click()
        self.window.resize(1100, 620)
        run_events_for(50)
        self.assertTrue(self.panel.expand.isChecked())
        self.assertIs(self.panel.graph.canvas.selected_point, point)
        self.assertIs(graph.canvas.selected_point, point)
        self.assertTrue(self.window.search_splitter.handle(1).isVisible())

    def test_compact_window_keeps_the_board_clock_and_move_list_usable(self):
        self.start("pause", "pause")
        self.wait(lambda: self.panel.isVisible())
        self.panel.expand.click()
        self.window.resize(850, 450)
        self.wait(lambda: self.window.panel_button.isVisible())
        self.assertEqual(self.window.width(), 850)
        self.assertTrue(all(seat.isVisible() for seat in self.window.board_display_group.seats.values()))
        self.assertTrue(self.window.undo_button.isVisible())
        self.assertGreater(self.window.board_widget.width(), 250)
        self.window.page_button.click()
        self.assertTrue(self.window.move_list_widget.isVisible())
        self.assertGreaterEqual(self.window.move_list_widget.height(), self.window.LIVE_MOVE_LIST_MIN_HEIGHT)
        self.window.panel_button.click()
        self.wait(lambda: self.panel.details.isVisible())
        self.show_graph()
        self.panel.enlarge.click()
        self.assertTrue(self.panel._dialog.isVisible())

    def test_bottom_panel_spans_the_play_area_and_restores_its_height(self):
        self.window.resize(1180, 820)
        self.start("pause", "pause")
        splitter = self.window.search_splitter
        self.wait(lambda: self.panel.isVisible() and splitter.sizes()[1] > 0)
        top, bottom = splitter.sizes()
        self.assertAlmostEqual(bottom / (top + bottom), 0.28, delta=0.02)
        self.assertIs(splitter.widget(1), self.panel)
        self.assertEqual(self.panel.width(), splitter.widget(0).width())
        self.assertTrue(splitter.widget(0).isAncestorOf(self.window.board_display_group))
        self.assertTrue(splitter.widget(0).isAncestorOf(self.window.move_list_widget))
        black, white = self.panel.summaries.values()
        self.assertEqual(black.y(), white.y())
        self.assertLess(black.x(), white.x())

        self.action.trigger()
        self.wait(lambda: splitter.sizes()[1] == 0)
        self.assertEqual(splitter.widget(0).height(), splitter.contentsRect().height())
        self.assertFalse(splitter.handle(1).isVisible())
        self.action.trigger()
        self.wait(lambda: splitter.handle(1).isVisible())
        self.assertAlmostEqual(splitter.sizes()[1], bottom, delta=2)

    def test_splitter_drag_and_resize_keep_one_board_and_stand_scale(self):
        self.window.resize(1180, 820)
        self.start("pause", "pause")
        splitter = self.window.search_splitter
        self.wait(lambda: splitter.handle(1).isVisible())
        self.panel.expand.click()
        handle = splitter.handle(1)
        before = splitter.sizes()[1]
        center = handle.rect().center()
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
        QTest.mouseMove(handle, center + QPoint(0, -80))
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=handle.rect().center())
        self.wait(lambda: splitter.sizes()[1] >= before + 40)
        dragged = splitter.sizes()[1]
        self.action.trigger()
        self.action.trigger()
        self.assertAlmostEqual(splitter.sizes()[1], dragged, delta=2)

        self.window.resize(850, 485)
        self.wait(lambda: splitter.width() == 850)
        group = self.window.board_display_group
        widgets = (group.board_widget, group.black_hand_stand, group.white_hand_stand)
        transform = fit_transform(QRectF(group.contentsRect()), GROUP_WIDTH, GROUP_HEIGHT)
        for widget, base in zip(widgets, group_rects(False), strict=True):
            bounds, local = transform.child(base)
            self.assertEqual(widget.geometry(), bounds)
            self.assertEqual(widget._display_transform, local)
        self.assertGreaterEqual(self.window.move_list_widget.height(), self.window.LIVE_MOVE_LIST_MIN_HEIGHT)
        self.assertTrue(all(seat.isVisible() for seat in group.seats.values()))
        self.window.panel_button.click()
        self.assertTrue(self.panel.isVisible())
        self.window.resize(1180, 820)
        self.wait(lambda: splitter.handle(1).isVisible())
        self.assertAlmostEqual(splitter.sizes()[1], dragged, delta=2)

    def test_both_pvs_and_graph_use_the_same_match_without_changing_the_board(self):
        self.start("play", "play")
        self.wait(lambda: self.match.is_ended() and not self.game._engines)
        board = self.game.position.get_board()
        hands = self.game.position.get_hands()
        moves = self.game.position.get_move_history()
        chess_row_count = self.window.move_list_widget.count()
        self.assertIsNone(self.match.match_clock.turn_started_at)
        expected_clock_text = self.game.get_clock_display_text()
        self.assertNotIn("--:--", expected_clock_text)
        self.wait(lambda: self.window.clock_label.text() == expected_clock_text)
        clock_text = self.window.clock_label.text()
        conversion_threads = set()

        def record_thread(*args, **kwargs):
            conversion_threads.add(get_ident())
            return format_principal_variation(*args, **kwargs)

        with patch("source.gui.search_info_panel.format_principal_variation", side_effect=record_thread):
            self.panel.expand.click()
            black, white = self.panel.info_texts.values()
            self.wait(lambda: all("【対局】" in editor.toPlainText() for editor in (black, white)))
            self.assertEqual(len(conversion_threads), 1)
            self.assertIn("先手AI", black.toPlainText())
            self.assertIn("後手AI", white.toPlainText())
            self.assertLess(black.mapTo(self.panel, QPoint()).x(), white.mapTo(self.panel, QPoint()).x())
            self.panel.selections["black"].setCurrentIndex(1)
            self.assertIn("選択した探索結果はありません", black.toPlainText())
            self.assertIn("後手AI", white.toPlainText())
            self.panel.selections["black"].setCurrentIndex(2)
            self.show_graph()
            self.wait(lambda: self.panel.graph.canvas.data is not None)
            self.assertGreater(self.panel.graph.canvas.width(), self.window.width() * 0.8)
            self.panel.tabs.setCurrentIndex(0)

        self.assertEqual(self.game.position.get_board(), board)
        self.assertEqual(self.game.position.get_hands(), hands)
        self.assertEqual(self.game.position.get_move_history(), moves)
        self.assertEqual(self.window.move_list_widget.count(), chess_row_count)
        self.assertIsNone(self.match.match_clock.turn_started_at)
        self.assertEqual(self.game.get_clock_display_text(), clock_text)
        self.assertEqual(self.window.clock_label.text(), clock_text)

    def test_hidden_bottom_panel_stops_polling_and_graph_paints(self):
        class PaintCounter(QObject):
            paints = 0

            def eventFilter(self, watched, event):
                if event.type() == QEvent.Type.Paint:
                    self.paints += 1
                return False

        self.start("play")
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.action.trigger()
        self.show_graph()
        self.wait(lambda: self.panel.graph.canvas.data is not None)
        counter = PaintCounter(self.panel)
        self.panel.graph.canvas.installEventFilter(counter)
        self.action.trigger()
        with patch.object(self.game, "search_info_snapshot", wraps=self.game.search_info_snapshot) as snapshot:
            with patch.object(self.game, "evaluation_history", wraps=self.game.evaluation_history) as history:
                self.window._refresh_search_panel()
                run_events_for(340)
                snapshot.assert_not_called()
                history.assert_not_called()
        self.assertEqual(counter.paints, 0)
        self.assertFalse(self.window._search_timer.isActive())
        self.assertIsNone(self.panel.graph.canvas.data)


class SearchInfoWidgetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def context(self, search=1):
        return SearchContext(search, SearchEngine(1, USIIdentity(name="長いエンジン名" * 18)),
                             SearchPosition.capture(Position(keep_undo=False)), 10, phase_ply=11)

    def snapshot(self, search, *bodies):
        context = self.context(search)
        accumulator = SearchInfoAccumulator(context)
        for body in bodies:
            accumulator.update(USIParser.parse_info(body))
        result = MatchSearchResult(SearchUpdate(accumulator.snapshot()), SearchStatus.SEARCHING)
        return MatchSearchSnapshot(1, SeatSearchInfo(result, None), SeatSearchInfo(None, None), None)

    def test_partial_fields_raw_text_long_name_and_stale_async_result(self):
        panel = SearchInfoPanel()
        panel.resize(230, 500)
        panel.show()
        panel.expand.click()
        self.addCleanup(destroy_widgets, panel)
        self.addCleanup(panel.shutdown)
        release = Event()
        self.addCleanup(release.set)
        start = Event()
        old = self.snapshot(1, "depth 2 score cp -40", "depth 3 pv N*1f", "nodes 35")
        new = self.snapshot(2, "depth 4 score cp 45 pv S*1f")

        def convert(context, *_args, **_kwargs):
            if context.search_id == 1:
                start.set()
                release.wait(3)
                return PrincipalVariation(("OLD",), ())
            return PrincipalVariation(("NEW",), ())

        with patch("source.gui.search_info_panel.format_principal_variation", side_effect=convert):
            panel.refresh(old, {"black": "NNUE"}, "")
            self.assertTrue(start.wait(1))
            text = panel.info_texts["black"].toPlainText()
            self.assertIn("別のinfo行", text)
            self.assertIn("info nodes 35", text)
            self.assertIn("深さ 2", text)
            self.assertIn("深さ 3", text)
            panel.refresh(new, {"black": "NNUE"}, "")
            release.set()
            self.assertTrue(wait_for_qt(lambda: not panel.busy, seconds=3))
            panel.refresh(new, {"black": "NNUE"}, "")
            self.assertTrue(wait_for_qt(lambda: not panel.busy, seconds=3))
            panel.refresh(new, {"black": "NNUE"}, "")
        self.assertIn("NEW", panel.info_texts["black"].toPlainText())
        self.assertNotIn("OLD", panel.info_texts["black"].toPlainText())
        self.assertIn("長いエンジン名" * 18, panel.summaries["black"].toolTip())

    def test_graph_marker_details_and_retained_range(self):
        graph = EvaluationGraph(expanded=True)
        graph.resize(470, 360)
        graph.show()
        self.addCleanup(destroy_widgets, graph)
        context = self.context()
        move = move_from_usi("N*1f")
        mate = EvaluationPoint(context, move, RawSearchScore(ScoreKind.MATE, "-2"),
                               MateScore("white", 2, ScoreBound.EXACT), 5, 7)
        bounded = EvaluationPoint(self.context(2), move, RawSearchScore(ScoreKind.CP, "42", ScoreBound.LOWER),
                                  CentipawnScore(42, ScoreBound.LOWER), 4, 6)
        graph.set_data(EvaluationGraphData(EvaluationHistory(1, (bounded, mate), 8), 16, 12, ("black",)))
        graph.canvas.grab()
        self.assertIn("8手以前は保持範囲外", graph.range.text())
        self.assertEqual(graph.canvas.data.first_ply, 9)
        self.assertEqual(len(graph.canvas._hits), 2)
        self.assertIs(graph.canvas.point_at(QPointF(graph.canvas._hits[1][0])), mate)
        QTest.mouseClick(graph.canvas, Qt.MouseButton.LeftButton, pos=graph.canvas._hits[1][0].toPoint())
        self.assertIn("後手が2手で詰ます", graph.details.text())
        self.assertIn("探索深さ 5", graph.details.text())

    def test_wdl_gui_perspectives_draw_exact_limits_and_keep_selection_when_score_is_missing(self):
        graph = EvaluationGraph(expanded=True)
        graph.resize(500, 390)
        graph.show()
        self.addCleanup(destroy_widgets, graph)
        black = self.context()
        white = replace(black, search_id=2, position=replace(black.position, side_to_move="white"),
                        confirmed_plies=11, phase_ply=12)
        move = move_from_usi("N*1f")
        decisive = WinDrawLoss("v1", "decisive-v1", "placement", 1000, 0, 0)
        points = (WinRatePoint(black, move, decisive, 4), WinRatePoint(white, move, decisive, 4))
        data = WinRateGraphData(WinRateHistory(points, None), 12, 12, ("black", "white"))
        graph.set_data(data)
        graph.canvas.grab()
        black_top, white_top = [location.y() for location, _ in graph.canvas._hits]
        self.assertEqual(black_top, white_top)
        graph.set_data(replace(data, perspective=WinRatePerspective.OWN))
        graph.canvas.grab()
        black_top_own, white_bottom = [location.y() for location, _ in graph.canvas._hits]
        self.assertEqual(black_top_own, black_top)
        self.assertGreater(white_bottom, white_top)
        self.assertIn("◆ 探索判定", graph.range.text())
        graph.set_selection(points[0])
        self.assertIn("先手AI自身の勝率 100.0%", graph.details.text())
        graph.set_selection(points[1])
        self.assertIn("後手AI自身の勝率 0.0%", graph.details.text())
        self.assertIn("探索判定", graph.details.text())

        graph.set_data(EvaluationGraphData(EvaluationHistory(1, (), 0), 12, 12, ("black", "white")))
        self.assertIsNone(graph.canvas.selected_point)
        self.assertIs(graph.selection, points[1])
        self.assertIn("配置11手確定", graph.details.text())
        self.assertIn("評価値未取得", graph.details.text())
        graph.set_data(data)
        self.assertIs(graph.canvas.selected_point, points[1])
        self.assertIn("先手の勝率 100.0%", graph.details.text())
