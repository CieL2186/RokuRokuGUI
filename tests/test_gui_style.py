"""Visual and keyboard contracts for the shared GUI presentation."""
from dataclasses import replace
import unittest

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QStyleOptionViewItem

from qt_test_support import destroy_widgets, run_events_for
from source.controller.match_search_info import WinRateHistory, WinRatePoint
from source.engine.search_info import SearchContext, SearchEngine, SearchPosition
from source.engine.usi_parser import USIIdentity, WinDrawLoss, move_from_usi
from source.core.position import Position
from source.gui.evaluation_graph import EvaluationGraph, WinRateGraphData, WinRatePerspective
from source.gui.match_setting_dialog import MatchSettingDialog
from source.gui.move_list_widget import MoveListWidget
from source.gui.record_analysis_panel import RecordAnalysisPanel
from source.gui.search_info_panel import SearchInfoPanel


class PanelStyleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(self.app.setFont, QFont(self.app.font()))
        font_id = QFontDatabase.addApplicationFont("C:/Windows/Fonts/meiryo.ttc")
        if font_id >= 0:
            self.addCleanup(QFontDatabase.removeApplicationFont, font_id)
            self.app.setFont(QFont("Meiryo UI", 9))

    def show(self, widget, width=640, height=420):
        self.addCleanup(destroy_widgets, widget)
        widget.resize(width, height)
        widget.show()
        run_events_for(20)

    def test_selected_replay_row_has_weight_and_phase_rows_are_not_moves(self):
        moves = MoveListWidget(follow_selection_on_resize=True)
        self.show(moves, 220, 160)
        labels = ("▲１六桂", "△６一角") + ("▲３四歩",) * 300
        moves.set_replay_moves(labels, placement_plies=2)
        moves.select_replay_ply(302)
        selected = moves.currentIndex()
        self.assertEqual(moves.replay_ply_at(selected.row()), 302)
        self.assertEqual(moves.currentItem().text(), "300. ▲３四歩")
        self.assertIsNone(moves.replay_ply_at(4))
        self.assertFalse(moves.item(4).flags() & Qt.ItemFlag.ItemIsSelectable)
        option = QStyleOptionViewItem()
        moves.itemDelegate().initStyleOption(option, selected)
        self.assertTrue(option.font.bold())
        self.assertTrue(moves.viewport().rect().contains(moves.visualRect(selected).center()))

    def test_compact_graph_legend_and_controls_fit_in_both_modes(self):
        panel = RecordAnalysisPanel()
        self.show(panel, 624, 357)
        self.addCleanup(panel.shutdown)
        for mode in (0, 1):
            panel.graph_mode.setCurrentIndex(mode)
            run_events_for(20)
            legend = panel.graph_legend
            self.assertGreaterEqual(legend.width(), legend.fontMetrics().horizontalAdvance(legend.text()))
            self.assertEqual(legend.toolTip(), legend.text())
            self.assertEqual(panel.axis.isVisible(), mode == 0)
            self.assertTrue(panel.expand_button.isVisible())
            self.assertLessEqual(panel.graph_controls.geometry().right(), panel.tabs.width())
            if mode:
                self.assertIn("◇ 試験的推定", legend.text())
        panel.tabs.setCurrentIndex(1)
        self.assertFalse(panel.graph_controls.isVisible())
        panel.tabs.setCurrentIndex(0)
        self.assertEqual(panel.graph_mode.currentIndex(), 1)

    def test_keyboard_walks_measured_points_and_uses_white_loss_probability(self):
        graph = EvaluationGraph()
        self.show(graph)
        context = SearchContext(1, SearchEngine(1, USIIdentity(name="長いエンジン名" * 20)),
                                SearchPosition.capture(Position(keep_undo=False)), 8, phase_ply=9)
        white = replace(context, search_id=2, position=replace(context.position, side_to_move="white"),
                        confirmed_plies=11, phase_ply=12)
        move = move_from_usi("N*1f")
        wdl = WinDrawLoss("v1", "decisive-v1", "placement", 1000, 0, 0)
        points = (WinRatePoint(context, move, wdl, 4), WinRatePoint(white, move, wdl, 4))
        graph.set_data(WinRateGraphData(WinRateHistory(points, None), 12, 12, ("black", "white"),
                                        perspective=WinRatePerspective.OWN))
        graph.canvas.grab()
        QTest.keyClick(graph.canvas, Qt.Key.Key_Right)
        self.assertIs(graph.selection, points[0])
        QTest.keyClick(graph.canvas, Qt.Key.Key_Right)
        self.assertIs(graph.selection, points[1])
        self.assertIn("後手AI 0.0%", graph.range.text())
        QTest.keyClick(graph.canvas, Qt.Key.Key_Left)
        self.assertIs(graph.selection, points[0])

    def test_compact_search_keeps_seat_details_and_full_tooltip(self):
        panel = SearchInfoPanel()
        self.show(panel, 624, 357)
        self.addCleanup(panel.shutdown)
        panel.expand.click()
        label = panel.summaries["black"]
        name = "長いエンジン名" * 45
        label.set_lines(("先手AI　探索中", "先手 59.0%　引分 10.0%　後手 31.0%", name))
        self.assertIn("後手 31.0%", label.text())
        self.assertIn(name, label.toolTip())
        self.assertIn("…", label.text())
        self.assertTrue(panel.info_texts["black"].tabChangesFocus())
        self.assertTrue(panel.info_texts["black"].isReadOnly())

    def test_match_buttons_keep_standard_roles_in_japanese(self):
        dialog = MatchSettingDialog()
        self.show(dialog)
        buttons = dialog.findChild(QDialogButtonBox)
        self.assertEqual(buttons.button(QDialogButtonBox.StandardButton.Ok).text(), "対局開始")
        self.assertEqual(buttons.button(QDialogButtonBox.StandardButton.Cancel).text(), "キャンセル")
        self.assertEqual(dialog.tabs.count(), 3)
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.assertFalse(dialog.isVisible())
