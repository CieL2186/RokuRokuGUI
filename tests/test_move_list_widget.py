from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QListWidget, QStyle, QStyleOptionViewItem

from qt_test_support import destroy_main_window, destroy_widgets, run_events_for
from source.gui.main_window import MainWindow
from source.gui.move_list_widget import MoveListWidget
from source.kifu.ki2_reader import parse_ki2
from test_ki2_reader import standard_document


GROUP = QPalette.ColorGroup
ROLE = QPalette.ColorRole
STATE = QStyle.StateFlag


def theme_palette(*, dark):
    palette = QPalette()
    palette.setColor(ROLE.Base, QColor("#242424" if dark else "#ffffff"))
    palette.setColor(ROLE.AlternateBase, QColor("#2e2e2e" if dark else "#f3f3f3"))
    palette.setColor(ROLE.Text, QColor("#f0f0f0" if dark else "#222222"))
    palette.setColor(ROLE.Highlight, QColor("#23577f" if dark else "#24558c"))
    palette.setColor(ROLE.HighlightedText, QColor("#ffffff"))
    palette.setColor(GROUP.Inactive, ROLE.Highlight, QColor("#3a5c75" if dark else "#4b6480"))
    palette.setColor(GROUP.Disabled, ROLE.Text, QColor("#9a9a9a" if dark else "#696969"))
    palette.setColor(GROUP.Disabled, ROLE.Highlight, QColor("#3f3f3f" if dark else "#d0d0d0"))
    palette.setColor(GROUP.Disabled, ROLE.HighlightedText, QColor("#fafafa" if dark else "#333333"))
    return palette


def luminance(color):
    channels = (color.redF(), color.greenF(), color.blueF())
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
    return sum(weight * value for weight, value in zip((0.2126, 0.7152, 0.0722), linear, strict=True))


class MoveListPaletteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(self.app.setPalette, QPalette(self.app.palette()))

    def assert_uses_standard_colors(self, item):
        self.assertIsNone(item.data(Qt.ItemDataRole.ForegroundRole))
        self.assertIsNone(item.data(Qt.ItemDataRole.BackgroundRole))

    def test_normal_alternate_and_selected_rows_inherit_palette_in_each_color_group(self):
        view = MoveListWidget()
        self.addCleanup(destroy_widgets, view)
        self.addCleanup(view.close)
        view.set_moves([("black", "6e6d"), ("white", "1b1c")])
        view.show()
        self.assertTrue(view.alternatingRowColors())
        self.assertEqual(view.currentRow(), 1)

        states = (
            (GROUP.Active, STATE.State_Enabled | STATE.State_Active),
            (GROUP.Active, STATE.State_Enabled | STATE.State_Active | STATE.State_HasFocus),
            (GROUP.Inactive, STATE.State_Enabled),
            (GROUP.Disabled, STATE.State_None),
        )
        for dark in (False, True):
            self.app.setPalette(theme_palette(dark=dark))
            self.app.processEvents()
            for index, row_background in enumerate((ROLE.Base, ROLE.AlternateBase)):
                item = view.item(index)
                self.assert_uses_standard_colors(item)
                for group, state in states:
                    for selected in (False, True):
                        with self.subTest(dark=dark, index=index, state=state, selected=selected):
                            option = QStyleOptionViewItem()
                            option.initFrom(view)
                            option.state = state | STATE.State_Selected if selected else state
                            if index:
                                option.features |= QStyleOptionViewItem.ViewItemFeature.Alternate
                            view.itemDelegate().initStyleOption(option, view.indexFromItem(item))
                            text_role = ROLE.HighlightedText if selected else ROLE.Text
                            background_role = ROLE.Highlight if selected else row_background
                            text = option.palette.color(group, text_role)
                            background = option.palette.color(group, background_role)
                            self.assertEqual(text, self.app.palette().color(group, text_role))
                            self.assertEqual(background, self.app.palette().color(group, background_role))
                            if group != GROUP.Disabled:
                                low, high = sorted((luminance(text), luminance(background)))
                                self.assertGreaterEqual((high + 0.05) / (low + 0.05), 4.5)

    def test_palette_changes_preserve_existing_rows_scroll_and_latest_selection(self):
        self.app.setPalette(theme_palette(dark=False))
        view = MoveListWidget()
        self.addCleanup(destroy_widgets, view)
        self.addCleanup(view.close)
        view.resize(250, 140)
        view.set_moves([("black", "6e6d"), ("white", "1b1c")] * 20)
        view.show()
        self.app.processEvents()
        view.setCurrentRow(19)
        current = view.currentItem()
        view.scrollToItem(current, QListWidget.ScrollHint.PositionAtCenter)
        self.app.processEvents()
        before = (view.count(), view.currentRow(), view.verticalScrollBar().value(), current.text())
        self.assertGreater(before[2], 0)

        for dark in (True, False):
            self.app.setPalette(theme_palette(dark=dark))
            self.app.processEvents()
            self.assertEqual((view.count(), view.currentRow(), view.verticalScrollBar().value(), current.text()), before)
            self.assertIs(view.currentItem(), current)
            self.assert_uses_standard_colors(current)
        self.app.setPalette(theme_palette(dark=True))
        view.add_move("black", "5e5d")
        self.assertEqual(view.currentRow(), 40)
        self.assertEqual(view.currentItem().text(), "41. ▲ 5e5d")
        self.assertGreater(view.verticalScrollBar().value(), before[2])
        self.assert_uses_standard_colors(current)
        self.assert_uses_standard_colors(view.currentItem())

    def test_ended_game_and_replay_keep_navigation_when_palette_changes(self):
        self.app.setPalette(theme_palette(dark=False))
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        settings = QSettings(str(Path(temp.name) / "window.ini"), QSettings.Format.IniFormat)
        window = MainWindow(kifu_settings=settings)
        self.addCleanup(destroy_main_window, window)
        self.addCleanup(window.close)
        window.show()
        game = window.controller
        record = parse_ki2(standard_document(moves="▲６四歩 △１三歩")).record
        game._request_new_game({}, record.initial_position.to_position())
        for move in record.moves:
            self.assertTrue(game.submit_human_move(move))
        live = window.move_list_widget
        self.assertEqual([live.item(row).text() for row in range(live.count())], ["1. ▲ 6e6d", "2. △ 1b1c"])
        for row in range(live.count()):
            self.assert_uses_standard_colors(live.item(row))
        game.interrupt_match()
        self.assertTrue(game.is_ended())
        live.setCurrentRow(0)
        live_item = live.currentItem()
        self.assertTrue(window.request_current_replay())
        deadline = time.monotonic() + 4
        while window._replay is None and time.monotonic() < deadline:
            run_events_for(5)
        self.assertIsNotNone(window._replay)
        replay = window.replay_panel.move_list
        before = (replay.currentRow(), replay.verticalScrollBar().value())

        self.app.setPalette(theme_palette(dark=True))
        self.app.processEvents()
        self.assertEqual((replay.currentRow(), replay.verticalScrollBar().value()), before)
        for row in range(replay.count()):
            self.assert_uses_standard_colors(replay.item(row))
        QTest.mouseClick(replay.viewport(), Qt.MouseButton.LeftButton,
                         pos=replay.visualItemRect(replay.item(0)).center())
        self.assertEqual(window._replay.ply, 0)
        QTest.keyClick(replay, Qt.Key.Key_Down)
        self.assertEqual(window._replay.ply, 1)
        self.assertEqual(window.board_widget.last_move_squares, ("6e", "6d"))
        window.replay_panel.return_button.click()
        self.assertIsNone(window._replay)
        self.assertIs(live.currentItem(), live_item)
        self.assert_uses_standard_colors(live_item)
