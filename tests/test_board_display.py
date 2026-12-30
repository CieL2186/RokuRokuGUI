from functools import partial
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_main_window, destroy_widgets
from source.controller.end_settings import Adjudication
from source.controller.match_clock import ClockResult
from source.controller.match_controller import EndReason, GameState
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.gui import board_geometry as geometry
from source.gui.board_display_group import BoardDisplayGroup
from source.gui.board_widget import BoardWidget
from source.gui.hand_stand_widget import HandStandWidget
from source.gui.main_window import MainWindow
from source.kifu.ki2_reader import parse_ki2
from test_impasse import contested_position
from test_ki2_reader import artificial_document, standard_document


TEST_ENGINE = Path(__file__).resolve().with_name("fixtures") / "usi_engine.py"
CLOCK = {"time_mode": "increment", "main_time_min": 1, "increment_ms": 5000, "lose_on_time": True}


def mouse_press(widget, point):
    event = QMouseEvent(QEvent.Type.MouseButtonPress, point, widget.mapToGlobal(point),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, event)


def hand_point(stand, rect):
    return stand._transform().map_rect(rect).center()


class PaintCounter(QObject):
    def __init__(self, widget):
        super().__init__(widget)
        self.paints = 0
        widget.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint:
            self.paints += 1
        return False


class BoardGeometryTest(unittest.TestCase):
    def test_reference_rectangles_and_stand_swap(self):
        board, black, white = geometry.group_rects(False)
        self.assertEqual(board, QRectF(200, 0, 448, 461.2))
        self.assertAlmostEqual(black.x(), 658)
        self.assertAlmostEqual(black.y(), 141.2)
        self.assertEqual(black.size(), white.size())
        self.assertEqual(white, QRectF(0, 0, 190, 320))
        self.assertEqual(geometry.group_rects(True), (board, white, black))

    def test_common_fit_is_centered_and_satisfies_limiting_axis(self):
        for rect, expected in ((QRectF(8, 8, 848, 700), 1), (QRectF(2, 5, 1800, 461.2), 1),
                               (QRectF(0, 0, 424, 800), .5), (QRectF(0, 0, 2000, 922.4), 2)):
            with self.subTest(rect=rect):
                transform = geometry.fit_transform(rect, 848, 461.2)
                self.assertAlmostEqual(transform.scale, expected)
                mapped = transform.map_rect(QRectF(0, 0, 848, 461.2))
                self.assertAlmostEqual(mapped.center().x(), rect.center().x())
                self.assertAlmostEqual(mapped.center().y(), rect.center().y())
                self.assertLessEqual(mapped.width(), rect.width() + 1e-9)
                self.assertLessEqual(mapped.height(), rect.height() + 1e-9)
        empty = geometry.fit_transform(QRectF(0, 0, 0, 100), 848, 461.2)
        self.assertIsNone(empty.to_base(0, 0))

    def test_outward_rounded_child_preserves_fractional_origin(self):
        transform = geometry.DisplayTransform(1.25, 0.3, 0.4)
        bounds, local = transform.child(QRectF(3, 4, 5, 6))
        self.assertEqual(bounds.getRect(), (4, 5, 7, 8))
        self.assertAlmostEqual(local.x, .05)
        self.assertAlmostEqual(local.y, .4)
        self.assertAlmostEqual(local.scale, 1.25)
        point = local.to_base(1.3, 2.9)
        self.assertAlmostEqual(point.x(), 1)
        self.assertAlmostEqual(point.y(), 2)

    def test_all_squares_use_independent_screen_coordinates_in_both_orientations(self):
        for flipped in (False, True):
            files = "123456" if flipped else "654321"
            ranks = "fedcba" if flipped else "abcdef"
            for row, rank in enumerate(ranks):
                for col, file in enumerate(files):
                    center = QPointF(60 + col * 64, 63.6 + row * 67.2)
                    self.assertEqual(geometry.square_at(center, flipped), file + rank)
                    rect = geometry.square_rect(file + rank, flipped)
                    self.assertAlmostEqual(rect.center().x(), center.x())
                    self.assertAlmostEqual(rect.center().y(), center.y())
                    self.assertAlmostEqual(rect.height() / rect.width(), 1.05)

    def test_half_open_boundaries_and_coordinate_label_exclusion(self):
        cases = ((28, 30, "6a"), (91.999, 30, "6a"), (92, 30, "5a"), (28, 97.2, "6b"),
                 (411.999, 433.199, "1f"), (412, 30, None), (28, 433.2, None),
                 (27.999, 100, None), (60, 29.999, None))
        for x, y, square in cases:
            with self.subTest(point=(x, y)):
                self.assertEqual(geometry.square_at(QPointF(x, y), False), square)
        self.assertEqual(geometry.square_at(QPointF(92, 30), True), "2f")
        self.assertIsNone(geometry.square_rect("7a", False))


class BoardDisplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def show(self, widget):
        if isinstance(widget, MainWindow):
            self.addCleanup(destroy_main_window, widget)
        else:
            self.addCleanup(destroy_widgets, widget)
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        return widget

    def test_initial_large_narrow_wide_and_minimum_window(self):
        window = self.show(MainWindow())
        window.clock_timer.stop()
        group = window.board_display_group
        for width, height in ((1120, 720), (1536, 960), (1400, 430), (860, 940), (1, 1)):
            with self.subTest(size=(width, height)):
                window.resize(width, height)
                self.app.processEvents()
                expected = min(group.width() / 848, group.height() / 461.2)
                self.assertAlmostEqual(group.scale, expected)
                self.assertGreaterEqual(group.scale * 64, 42)
                for widget, dimensions in ((group.board_widget, (448, 461.2)),
                                           (group.black_hand_stand, (190, 320)),
                                           (group.white_hand_stand, (190, 320))):
                    self.assertTrue(group.rect().contains(widget.geometry()))
                    self.assertLess(abs(widget.width() - dimensions[0] * group.scale), 2)
                    self.assertLess(abs(widget.height() - dimensions[1] * group.scale), 2)
                    self.assertAlmostEqual(widget._transform().scale, group.scale)
                self.assertGreater(window.move_list_widget.height(), 90)
                for seat in group.seats.values():
                    self.assertTrue(seat.isVisible())
                    self.assertTrue(group.rect().contains(seat.geometry()))
                    self.assertFalse(seat.geometry().intersects(group.board_widget.geometry()))
                pixmap = window.grab()
                self.assertAlmostEqual(pixmap.devicePixelRatio(), window.devicePixelRatioF())
                self.assertLess(abs(pixmap.width() - window.width() * pixmap.devicePixelRatio()), 1)
        self.assertEqual(window.size(), window.minimumSize())
        self.assertFalse(window.move_list_widget.isVisible())
        window.page_button.click()
        self.assertTrue(window.move_list_widget.isVisible())
        window.resize(1120, 720)
        self.app.processEvents()
        self.assertGreater(window.move_list_widget.mapToGlobal(window.move_list_widget.rect().topLeft()).x(),
                           group.mapToGlobal(group.rect().topRight()).x())

    def test_subpixel_click_before_repaint_after_resize_and_flip(self):
        group = self.show(BoardDisplayGroup())
        group.resize(863, 677)
        self.app.processEvents()
        board = group.board_widget
        counter = PaintCounter(board)
        hits = []
        board.square_clicked.connect(hits.append)
        group.resize(559, 327)
        self.assertEqual(counter.paints, 0)
        offset = board._transform()
        s = group.scale
        self.assertNotEqual(offset.x, 0)
        # x=92 is the boundary between the first two files at base scale.
        mouse_press(board, QPointF(offset.x + 91.999 * s, offset.y + 40 * s))
        mouse_press(board, QPointF(offset.x + 92.001 * s, offset.y + 40 * s))
        mouse_press(board, QPointF(offset.x + 412 * s, offset.y + 40 * s))
        self.assertEqual(hits, ["6a", "5a"])
        group.set_flipped(True)
        self.assertEqual(counter.paints, 0)
        mouse_press(board, QPointF(offset.x + 60 * s, offset.y + 40 * s))
        self.assertEqual(hits, ["6a", "5a", "1f"])

    def test_hand_stacks_and_badges_fit_independent_slots_for_all_inventory_cases(self):
        stand = HandStandWidget("black")
        scenarios = (
            dict.fromkeys(("K", "G", "S", "N", "L", "R", "B"), 1),
            {"P": 12, "L": 2, "N": 2, "S": 2, "G": 2, "R": 2},
            {"P": 12, "L": 2, "N": 2, "S": 2, "G": 2, "B": 2},
            {"P": 12, "L": 2, "N": 2, "S": 2, "G": 2, "R": 1, "B": 1},
        )
        surface = QRectF(0, 0, 190, 320)
        for counts in scenarios:
            with self.subTest(counts=counts):
                stand.set_hands(counts)
                slots = []
                for piece, count in counts.items():
                    item = stand.piece_layout(piece)
                    self.assertEqual(item.count, count)
                    self.assertEqual(len(item.images), min(count, 2))
                    self.assertTrue(surface.contains(item.slot))
                    for image in item.images:
                        self.assertTrue(item.slot.contains(image))
                    self.assertFalse(any(item.slot.intersects(prior) for prior in slots))
                    slots.append(item.slot)
                    if count == 1:
                        self.assertIsNone(item.badge)
                    else:
                        self.assertTrue(item.slot.contains(item.badge))
                        self.assertTrue(item.images[0].intersects(item.images[1]))
                        self.assertFalse(any(image.intersects(item.badge) for image in item.images))
        stand.set_hands({"P": 0})
        self.assertIsNone(stand.piece_layout("P"))

    def test_multiple_piece_layers_and_actual_count_are_painted_in_both_orientations(self):
        stand = self.show(HandStandWidget("white"))
        stand.resize(190, 320)
        stand.set_hands({"P": 12, "S": 1, "G": 2})
        normal = stand.grab()
        with (patch("source.gui.hand_stand_widget.draw_pixmap",
                    wraps=sys.modules["source.gui.hand_stand_widget"].draw_pixmap) as draw,
              patch.object(stand, "_draw_count", wraps=stand._draw_count) as counts):
            stand.set_flipped(True)
            flipped = stand.grab()
        self.assertGreaterEqual(draw.call_count, 6)  # stand + five piece images
        self.assertEqual([call.args[-1] for call in counts.call_args_list][-2:], [12, 2])
        calls = [call for call in draw.call_args_list if call.kwargs.get("flipped")]
        self.assertEqual(len(calls), 5)
        pawn = stand.piece_layout("P")
        dpr = normal.devicePixelRatio()
        physical = geometry.DisplayTransform(dpr, 0, 0)
        # The pawn rotates, and the badge pixels stay fixed in viewer coordinates.
        badge = physical.map_rect(pawn.badge).toAlignedRect()
        face = physical.map_rect(pawn.images[-1]).toAlignedRect()
        self.assertEqual(normal.copy(badge).toImage(), flipped.copy(badge).toImage())
        self.assertNotEqual(normal.copy(face).toImage(), flipped.copy(face).toImage())

    def test_hand_transitions_and_image_badge_clicks_before_paint(self):
        group = self.show(BoardDisplayGroup())
        group.resize(557, 303)
        group.set_turn_side("black")
        stand = group.black_hand_stand
        self.app.processEvents()
        counter = PaintCounter(stand)
        hits, cancels = [], []
        stand.hand_piece_clicked.connect(lambda side, piece: hits.append((side, piece)))
        stand.hand_cancel_requested.connect(cancels.append)

        stand.set_hands({"P": 1, "G": 2})
        one = stand.piece_layout("P")
        self.assertEqual(len(one.images), 1)
        self.assertIsNone(one.badge)
        stand.set_hands({"P": 2, "G": 2})
        two = stand.piece_layout("P")
        self.assertEqual(len(two.images), 2)
        badge = hand_point(stand, two.badge)
        for rect in (*two.images, two.badge):
            mouse_press(stand, hand_point(stand, rect))
        self.assertEqual(hits, [("black", "P")] * 3)
        stand.set_hands({"P": 1, "G": 2})
        self.assertIsNone(stand.piece_layout("P").badge)
        stand.set_hands({"G": 2})
        self.assertIsNone(stand.piece_layout("P"))
        mouse_press(stand, badge)
        self.assertEqual(hits, [("black", "P")] * 3)
        self.assertEqual(cancels, ["black"])
        group.set_flipped(True)
        self.assertLess(stand.x(), group.white_hand_stand.x())
        mouse_press(stand, hand_point(stand, stand.piece_layout("G").badge))
        self.assertEqual(hits[-1], ("black", "G"))
        QTest.mouseClick(stand, Qt.MouseButton.RightButton)
        self.assertEqual(cancels, ["black", "black"])
        self.assertEqual(counter.paints, 0)

    def test_promotion_panel_stays_on_board_and_near_all_36_targets_at_minimum_size(self):
        window = self.show(MainWindow())
        window.clock_timer.stop()
        window.resize(window.minimumSize())
        self.app.processEvents()
        board = window.board_widget
        for flipped in (False, True):
            window.flip_board_action.setChecked(flipped)
            for file in "123456":
                for rank in "abcdef":
                    square = file + rank
                    window._show_promotion_buttons(square)
                    panel = window.promotion_widget
                    self.assertTrue(board.rect().contains(panel.geometry()))
                    self.assertTrue(panel.geometry().intersects(board.get_square_rect(square)))
                    self.assertTrue(panel.rect().contains(window.promote_button.geometry()))
                    self.assertTrue(panel.rect().contains(window.no_promote_button.geometry()))
                    self.assertGreaterEqual(window.promote_button.width(), 34)
                    self.assertGreaterEqual(window.no_promote_button.height(), 32)
        window._hide_promotion_buttons()

    def test_last_move_corner_remains_visible_with_selection_and_legal_highlight(self):
        board = self.show(BoardWidget())
        board.resize(448, 462)
        board.set_display_transform(geometry.DisplayTransform(1, 0, 0))
        unmarked = board.grab().toImage()
        board.set_selected_square("6a")
        board.set_legal_target_squares(("6a", "5a"))
        board.set_last_move(Move("6a", "5a"))
        self.assertEqual(board.last_move_squares, ("6a", "5a"))
        for flipped in (False, True):
            board.set_flipped(flipped)
            pixmap = board.grab()
            dpr = pixmap.devicePixelRatio()
            image = pixmap.toImage()
            # Screen columns are independent of the mapping used by the painter.
            row = 5 if flipped else 0
            anchor_x, target_x = (380, 316) if flipped else (60, 124)
            y = round((63.6 + 67.2 * row) * dpr)
            for x in (anchor_x, target_x):
                self.assertNotEqual(image.pixelColor(round(x * dpr), y),
                                    unmarked.pixelColor(round(x * dpr), y))
            self.assertEqual(image.pixelColor(round(188 * dpr), y), unmarked.pixelColor(round(188 * dpr), y))
            for square, mark in (("6a", "#4b805e"), ("5a", "#247447")):
                rect = board.get_square_rect_f(square)
                x, y = round((rect.x() + 10) * dpr), round((rect.y() + 5) * dpr)
                self.assertEqual(image.pixelColor(x, y), QColor(mark))
        board.set_last_move(Move(None, "5b", drop_piece="P"))
        self.assertEqual(board.last_move_squares, ("5b",))
        board.set_last_move(None)
        self.assertEqual(board.last_move_squares, ())

    def test_original_image_cache_is_shared_and_stable_on_resize_and_flip(self):
        group = self.show(BoardDisplayGroup())
        group.board_widget.set_board({"6e": "P", "6b": "p"})
        group.set_hands({"black": {"P": 12}, "white": {"P": 2}})
        group.grab()
        self.assertEqual(group.images.image_count, 5)
        for size in ((550, 310), (1280, 900), (880, 470), (980, 910)):
            group.resize(*size)
            group.set_flipped(not group.board_widget.is_flipped())
            group.grab()
        self.assertEqual(group.images.image_count, 5)


class LiveBoardDisplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.addCleanup(destroy_main_window, self.window)
        self.window.clock_timer.stop()
        self.window.show()
        self.app.processEvents()
        self.controller = self.window.controller
        self.match = self.controller.match_controller
        self.board = self.window.board_widget
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.close()
        self.wait_until(lambda: not self.controller._engines and not self.window.isVisible())

    def wait_until(self, predicate):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.005)
        self.fail("Qt match transition timed out")

    def click_square(self, square):
        mouse_press(self.board, self.board.get_square_rect_f(square).center())

    def click_hand(self, side, piece):
        stand = self.window.black_hand_stand if side == "black" else self.window.white_hand_stand
        mouse_press(stand, hand_point(stand, stand.piece_layout(piece).images[-1]))

    def checkpoint(self, text=None, **settings):
        source = parse_ki2(standard_document() if text is None else text)
        self.controller._request_new_game(settings, source.record.initial_position.to_position())

    def stable_match_state(self):
        clock = self.controller.match_clock
        return (self.controller.position.repetition_key(), tuple(self.controller.position.move_history),
                self.match.state, self.match._active_search, self.match.match_id, self.match.result,
                clock.current_side, clock.turn_started_at, clock.snapshot_remaining())

    def assert_selection(self, *, square=None, hand=None, targets=()):
        player = self.match.current_player()
        self.assertEqual(player._selected_square, square)
        self.assertEqual(player._selected_hand_piece, hand)
        self.assertEqual(player._selected_hand_side, player.side if hand else None)
        self.assertEqual(self.board._selected_square, square)
        self.assertEqual(self.board._highlight_squares, set(targets))
        self.assertEqual(self.window.black_hand_stand.selected_piece, hand if player.side == "black" else None)
        self.assertEqual(self.window.white_hand_stand.selected_piece, hand if player.side == "white" else None)

    def test_switching_board_and_hand_selection_updates_frames_and_targets_for_either_side(self):
        cases = (("black", "2c", "3e", "P", "L"), ("white", "2d", "3b", "p", "l"))
        for side, pawn_square, lance_square, pawn, lance in cases:
            with self.subTest(side=side):
                other_side = "white" if side == "black" else "black"
                self.checkpoint(artificial_document({pawn_square: pawn, lance_square: lance}, side=side,
                                                   reserve=other_side, hand={"G": 1, "N": 1}), **CLOCK)
                self.window.flip_board_action.setChecked(side == "white")
                position = self.controller.position
                before = self.stable_match_state()
                gold_targets = position.get_legal_drop_squares("G")
                knight_targets = position.get_legal_drop_squares("N")
                self.assertGreater(len(gold_targets), len(knight_targets))

                self.click_hand(side, "G")
                self.assert_selection(hand="G", targets=gold_targets)
                self.click_hand(side, "N")
                self.assert_selection(hand="N", targets=knight_targets)
                self.window.resize(920, 570)
                self.window.flip_board_action.toggle()
                self.assert_selection(hand="N", targets=knight_targets)
                self.window.flip_board_action.toggle()
                self.click_square(pawn_square)
                self.assert_selection(square=pawn_square,
                                      targets={move.to_square for move in position.get_legal_moves_from(pawn_square)})
                self.click_square(lance_square)
                self.assert_selection(square=lance_square,
                                      targets={move.to_square for move in position.get_legal_moves_from(lance_square)})
                self.click_square(lance_square)
                self.assert_selection()
                self.click_square(pawn_square)
                self.click_hand(side, "G")
                self.assert_selection(hand="G", targets=gold_targets)
                self.click_hand(side, "G")
                self.assert_selection()
                self.assertEqual(self.stable_match_state(), before)

    def test_hand_stand_cancel_only_clears_selected_hand_on_matching_side(self):
        self.checkpoint(artificial_document({"2c": "P"}, hand={"G": 1}), **CLOCK)
        own_stand = self.window.black_hand_stand
        other_stand = self.window.white_hand_stand
        before = self.stable_match_state()
        self.click_square("2c")
        for stand in (own_stand, other_stand):
            for button in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton):
                QTest.mouseClick(stand, button, pos=QPoint(1, 1))
                self.assert_selection(square="2c", targets={"2b"})
        self.click_hand("white", "P")
        self.assert_selection(square="2c", targets={"2b"})

        targets = self.controller.position.get_legal_drop_squares("G")
        for cancel in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton):
            self.click_hand("black", "G")
            self.click_hand("white", "P")
            QTest.mouseClick(other_stand, Qt.MouseButton.RightButton, pos=QPoint(1, 1))
            self.assert_selection(hand="G", targets=targets)
            QTest.mouseClick(own_stand, cancel, pos=QPoint(1, 1))
            self.assert_selection()
        self.assertEqual(self.stable_match_state(), before)

    def test_illegal_attempts_keep_selection_and_legal_capture_and_drop_commit(self):
        self.checkpoint(artificial_document({"2d": "P", "2c": "p"}, hand={"G": 1, "P": 1}), **CLOCK)
        before = self.stable_match_state()
        self.click_hand("black", "P")
        pawn_targets = self.controller.position.get_legal_drop_squares("P")
        self.click_square("2e")
        self.assertIn("二歩", self.window.status_label.text())
        self.assert_selection(hand="P", targets=pawn_targets)
        self.click_square("2c")
        self.assertIn("駒のあるマスには打てません", self.window.status_label.text())
        self.assert_selection(hand="P", targets=pawn_targets)

        self.click_square("2d")
        self.click_square("5d")
        self.assertIn("そのマスには移動できません", self.window.status_label.text())
        self.assert_selection(square="2d", targets={"2c"})
        self.assertEqual(self.stable_match_state(), before)
        self.click_square("2c")
        self.assertEqual(self.controller.capture_game_record().record.moves, (Move("2d", "2c"),))
        self.assertEqual(self.controller.position.get_hand_count("black", "P"), 2)
        self.assert_selection()

        self.window.undo_button.click()
        self.click_square("2d")
        self.click_hand("black", "G")
        self.click_square("5d")
        self.assertEqual(self.controller.capture_game_record().record.moves, (Move(None, "5d", drop_piece="G"),))
        self.assert_selection()

    def test_placement_switches_or_cancels_big_pieces_until_set_and_undo_restores_both(self):
        self.controller._request_new_game(CLOCK, None)
        initial = self.stable_match_state()
        targets = {file + "f" for file in "123456"}
        self.click_hand("black", "R")
        self.click_hand("black", "B")
        self.assert_selection(hand="B", targets=targets)
        self.click_square("6e")
        self.assert_selection(hand="B", targets=targets)
        self.click_hand("black", "B")
        self.assert_selection()
        self.assertEqual(self.stable_match_state(), initial)
        self.click_hand("black", "B")
        self.click_hand("black", "R")
        self.click_square("6f")
        self.assertEqual(self.controller.position.get_piece_at("6f"), "R")
        self.assertEqual(self.controller.position.get_hand_count("black", "B"), 0)

        self.click_hand("white", "K")
        self.window.undo_button.click()
        self.assertEqual(self.controller.position.phase, "配置")
        self.assertIsNone(self.controller.position.get_piece_at("6f"))
        self.assertEqual(self.controller.position.get_hand_count("black", "R"), 1)
        self.assertEqual(self.controller.position.get_hand_count("black", "B"), 1)
        self.assert_selection()

    def test_promotion_pending_ignores_stand_input_then_can_cancel_or_commit(self):
        self.checkpoint(artificial_document({"2c": "P", "3e": "L"}, hand={"G": 1}), **CLOCK)
        self.click_square("2c")
        self.click_square("2b")
        player = self.match.current_player()
        pending = player._pending_promotion_moves
        self.assertTrue(self.window.promotion_widget.isVisible())
        before = self.stable_match_state()
        self.click_hand("black", "G")
        self.click_hand("white", "P")
        for stand in (self.window.black_hand_stand, self.window.white_hand_stand):
            for button in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton):
                QTest.mouseClick(stand, button, pos=QPoint(1, 1))
        self.assertIs(player._pending_promotion_moves, pending)
        self.assertTrue(self.window.promotion_widget.isVisible())
        self.assert_selection(square="2c", targets={"2b"})
        self.assertEqual(self.stable_match_state(), before)

        self.click_square("3e")
        self.assertIsNone(player._pending_promotion_moves)
        self.assertFalse(self.window.promotion_widget.isVisible())
        self.assert_selection(square="3e", targets={"3a", "3b", "3c", "3d"})
        self.click_square("2c")
        self.click_square("2b")
        QTest.mouseClick(self.window.promote_button, Qt.MouseButton.LeftButton)
        self.assertEqual(self.controller.capture_game_record().record.moves, (Move("2c", "2b", True),))
        self.assert_selection()

    def test_selection_inputs_are_ignored_during_engine_preparation_and_search(self):
        worker = partial(AIWorker, arguments=("-u", str(TEST_ENGINE), "hold"),
                         timeouts=EngineTimeouts(stop_ms=200, quit_ms=250))
        with patch("source.controller.game_controller.AIWorker", worker):
            self.controller._request_new_game({**CLOCK, "black_player": "AI", "black_engine_path": sys.executable}, None)
        for state in (GameState.PREPARING, GameState.WAIT_AI):
            with self.subTest(state=state):
                if state is GameState.WAIT_AI:
                    self.wait_until(lambda: self.match.state is state)
                self.assertIs(self.match.state, state)
                before = self.stable_match_state()
                self.click_hand("black", "K")
                self.click_square("6f")
                self.assertIsNone(self.window.black_hand_stand.selected_piece)
                self.assertIsNone(self.board._selected_square)
                self.assertFalse(self.board._highlight_squares)
                self.assertEqual(self.stable_match_state(), before)
        self.controller.interrupt_match()
        self.wait_until(lambda: not self.controller._engines)

    def test_selection_is_cleared_by_new_game_and_interruption_and_stays_clear_in_viewer(self):
        text = artificial_document({"2c": "P"}, hand={"G": 1})
        self.checkpoint(text, **CLOCK)
        self.click_hand("black", "G")
        self.checkpoint(text, **CLOCK)
        self.assert_selection()
        self.click_square("2c")
        self.controller.interrupt_match()
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
        self.assert_selection()
        before = self.stable_match_state()
        self.click_square("2c")
        self.click_hand("black", "G")
        self.assert_selection()
        self.assertEqual(self.stable_match_state(), before)

        self.assertTrue(self.window.request_current_replay())
        self.wait_until(lambda: self.window._replay is not None)
        self.click_square("2c")
        self.click_hand("black", "G")
        self.assert_selection()
        self.assertEqual(self.window._replay.ply, 0)
        self.assertEqual(self.stable_match_state(), before)
        self.window.replay_panel.return_button.click()
        self.assert_selection()

    def test_human_placement_exclusion_turn_owner_and_undo_follow_committed_display(self):
        for index, (file, piece) in enumerate(zip("654321", "RKGSNL", strict=True)):
            for side, rank in (("black", "f"), ("white", "a")):
                self.click_hand(side, piece)
                self.click_square(file + rank)
                self.assertEqual(self.board.last_move_squares, (file + rank,))
                if index == 0:
                    stand = self.window.black_hand_stand if side == "black" else self.window.white_hand_stand
                    self.assertIsNone(stand.piece_layout("B"))
                    self.assertIsNone(stand.piece_layout("R"))
        self.assertEqual(self.controller.position.phase, "対局")
        self.assertEqual(self.window.move_list_widget.count(), 12)
        self.assertEqual(self.controller.capture_game_record().record.plies, 0)
        self.window.turn_label.setText("後手")
        self.assertTrue(self.window.black_hand_stand.active)
        self.assertFalse(self.window.white_hand_stand.active)
        self.window.flip_board_action.setChecked(True)
        self.assertTrue(self.window.black_hand_stand.active)
        self.click_square("6e")
        self.click_square("6d")
        self.assertEqual(self.board.last_move_squares, ("6e", "6d"))
        self.window.undo_button.click()
        self.assertEqual(self.board.last_move_squares, ("1a",))
        self.window.undo_button.click()
        self.assertEqual(self.board.last_move_squares, ("1f",))
        self.assertEqual(self.controller.position.phase, "配置")
        self.controller.new_game()
        self.assertEqual(self.board.last_move_squares, ())

    def test_drop_and_promotion_choices_survive_resize_and_flip_with_one_committed_move(self):
        for promotes in (True, False):
            with self.subTest(promotes=promotes):
                self.checkpoint(artificial_document({"2c": "P"}, hand={"G": 1}), **CLOCK)
                self.click_square("2c")
                self.click_square("2b")
                self.assertTrue(self.window.promotion_widget.isVisible())
                before = self.stable_match_state()
                selection = self.board._selected_square, self.board._highlight_squares.copy()
                captured = self.controller.capture_game_record()
                self.window.resize(1536, 960)
                self.window.flip_board_action.toggle()
                self.window.resize(self.window.minimumSize())
                self.app.processEvents()
                self.assertEqual(self.stable_match_state(), before)
                self.assertEqual((self.board._selected_square, self.board._highlight_squares), selection)
                self.assertEqual(captured.record.plies, 0)
                self.assertEqual(self.window._promotion_square, "2b")
                self.assertTrue(self.window.promotion_widget.geometry().intersects(self.board.get_square_rect("2b")))
                QTest.mouseClick(self.window.promote_button if promotes else self.window.no_promote_button,
                                 Qt.MouseButton.LeftButton)
                self.assertEqual(self.controller.capture_game_record().record.moves, (Move("2c", "2b", promotes),))
                self.assertEqual(self.board.last_move_squares, ("2c", "2b"))
                self.window.undo_button.click()
                self.assertEqual(self.board.last_move_squares, ())
                self.click_hand("black", "G")
                self.click_square("5d")
                self.assertEqual(self.board.last_move_squares, ("5d",))
                self.assertEqual(self.controller.capture_game_record().record.moves,
                                 (Move(None, "5d", drop_piece="G"),))

    def test_rejected_and_timed_out_moves_do_not_replace_last_move(self):
        self.checkpoint(**CLOCK)
        self.click_square("6e")
        self.click_square("6d")
        snapshot = self.controller.capture_game_record()
        self.assertEqual(self.board.last_move_squares, ("6e", "6d"))
        self.click_square("1b")
        self.click_square("1d")
        self.assertEqual(self.board.last_move_squares, ("6e", "6d"))
        with patch.object(self.match.match_clock, "finish_turn", return_value=ClockResult(True, 65_001)):
            self.click_square("1c")
        self.assertIs(self.match.result.reason, EndReason.TIMEOUT)
        ended = self.controller.capture_game_record()
        self.assertEqual(ended.record.moves, snapshot.record.moves)
        self.assertEqual(ended.position_key, snapshot.position_key)
        self.assertEqual(self.board.last_move_squares, ("6e", "6d"))

    def test_resignation_interruption_mate_and_rematch_refresh_last_move(self):
        self.checkpoint()
        self.click_square("6e")
        self.click_square("6d")
        self.assertTrue(self.controller.resign(self.controller.human_turn_to_resign()))
        self.assertEqual(self.board.last_move_squares, ("6e", "6d"))
        self.checkpoint()
        self.assertEqual(self.board.last_move_squares, ())
        self.controller.interrupt_match()
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
        self.checkpoint(artificial_document({"2b": "R", "3b": "G", "2c": "G"}))
        self.click_square("2b")
        self.click_square("1b")
        QTest.mouseClick(self.window.no_promote_button, Qt.MouseButton.LeftButton)
        self.assertIs(self.match.result.reason, EndReason.CHECKMATE)
        self.assertEqual(self.board.last_move_squares, ("2b", "1b"))

        settings = {"mutual_entry_enabled": True, "mutual_entry_plies": 1,
                    "mutual_entry_adjudication": Adjudication.SWAP, "automatic_restart": True,
                    "black_name": "A", "white_name": "B"}
        self.controller._request_new_game(settings, contested_position())
        self.click_square("6b")
        self.click_square("5b")
        self.assertEqual(self.board.last_move_squares, ("6b", "5b"))
        self.wait_until(lambda: bool(self.controller.finished_matches))
        self.assertEqual(self.board.last_move_squares, ())
        self.assertEqual(self.controller.position.phase, "配置")
        self.assertEqual(self.controller._match_settings["black_name"], "B")

    def test_resize_and_flip_during_real_mock_usi_search_keep_state_and_allow_recovery(self):
        worker = partial(AIWorker, arguments=("-u", str(TEST_ENGINE), "hold"),
                         timeouts=EngineTimeouts(stop_ms=200, quit_ms=250))
        with patch("source.controller.game_controller.AIWorker", worker):
            self.checkpoint(**CLOCK, black_player="AI", black_engine_path=sys.executable)
        self.wait_until(lambda: self.match.state is GameState.WAIT_AI)
        snapshot = self.controller.capture_game_record()
        before = self.stable_match_state()
        for size in ((890, 750), (1536, 960), (990, 550)):
            self.window.resize(*size)
            self.window.flip_board_action.toggle()
            self.app.processEvents()
        after = self.controller.capture_game_record()
        self.assertEqual(self.stable_match_state(), before)
        self.assertEqual(after.position_key, snapshot.position_key)
        self.assertEqual(after.record.moves, snapshot.record.moves)
        self.assertEqual(after.record.metadata.clock_snapshot.committed, snapshot.record.metadata.clock_snapshot.committed)
        self.assertLessEqual(after.record.metadata.clock_snapshot.visible_remaining_ms,
                             snapshot.record.metadata.clock_snapshot.visible_remaining_ms)
        self.controller.interrupt_match()
        self.wait_until(lambda: not self.controller._engines)
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
