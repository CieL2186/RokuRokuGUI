from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractSlider, QApplication, QPlainTextEdit

from qt_test_support import destroy_widgets, wait_for_qt
from source.controller.match_controller import GameState
from source.core.move import Move
from source.debug_log import DebugLogLimits, LogContext, LogDirection, LogEngine, LogKind, LogSeat
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.gui.debug_window import DebugWindow
from source.gui.kifu_dialogs import SaveChoice
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat
from test_ai_move_pacing import ManualTimer
from test_engine_communication import FIXTURE, PYTHON
from test_impasse import contested_position


BOTH = (LogSeat.BLACK, LogSeat.WHITE)


def scope(seat, *, match=5, series=2, undo=4, phase="対局", number=1, search=None, name=None, roles=BOTH):
    latter = int(seat is LogSeat.WHITE)
    phase_ply = 2 * number - 1 + latter
    target = phase_ply + (12 if phase == "対局" else 0)
    return LogContext(seat, series_id=series, match_id=match,
                      search_id=search if search is not None else match * 100 + 2 * number + latter,
                      engine=LogEngine(match * 2 + latter, "test.exe", name or ("Alpha" if not latter else "Beta")),
                      turn_id=target * 10, revision=target * 10 + 1, undo_generation=undo, phase=phase,
                      confirmed_plies=target - 1, target_ply=target, phase_ply=phase_ply, seat_ply=number,
                      ai_seats=roles)


def choose(combo, value):
    index = next(i for i in range(combo.count()) if combo.itemData(i) == value)
    combo.setCurrentIndex(index)


class DebugLogViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = self.make_window()

    def make_window(self, limits=DebugLogLimits()):
        window = DebugWindow(limits)
        self.addCleanup(destroy_widgets, window)
        self.addCleanup(window.close)
        self.addCleanup(window.shutdown)
        window.show()
        return window

    def post(self, kind, text, context, direction=LogDirection.INTERNAL):
        self.window.inbox.post(kind, text, context, direction)

    def flush(self):
        for _ in range(100):
            if not self.window.inbox.stats()[0]:
                break
            self.window._drain()
        self.assertFalse(self.window.inbox.stats()[0])
        self.window._render()
        self.app.processEvents()

    def search(self, context, token, *, commit=True):
        for kind, text, direction in (
            (LogKind.SEARCH, "探索開始", LogDirection.INTERNAL),
            (LogKind.POSITION, f"position startpos moves {token}", LogDirection.SEND),
            (LogKind.GO, "go nodes 50000", LogDirection.SEND),
            (LogKind.INFO, f"info depth 3 pv {token}", LogDirection.RECEIVE),
            (LogKind.BESTMOVE, f"bestmove {token}", LogDirection.RECEIVE),
            (LogKind.COMMITTED if commit else LogKind.WAITING, token, LogDirection.INTERNAL),
        ):
            self.post(kind, text, context, direction)

    def text(self, pane=0):
        return self.window._active_panes()[pane].editor.toPlainText()

    def test_all_display_modes_and_hidden_pane_document(self):
        w = self.window
        self.search(scope(LogSeat.BLACK), "BLACK-TEXT")
        self.post(LogKind.SYSTEM, "SYSTEM-TEXT", LogContext())
        self.search(scope(LogSeat.WHITE), "WHITE-TEXT")
        self.flush()
        self.assertEqual(w.mode_combo.currentData(), "vertical")
        self.assertEqual(w.splitter.orientation(), Qt.Orientation.Vertical)
        self.assertLess(w.first_pane.y(), w.second_pane.y())
        self.assertIn("BLACK-TEXT", self.text())
        self.assertIn("WHITE-TEXT", self.text(1))
        self.assertNotIn("SYSTEM-TEXT", self.text() + self.text(1))
        choose(w.mode_combo, "horizontal")
        self.app.processEvents()
        self.assertEqual(w.splitter.orientation(), Qt.Orientation.Horizontal)
        self.assertLess(w.first_pane.x(), w.second_pane.x())
        for mode, wanted, absent in (("black", "BLACK-TEXT", "WHITE-TEXT"), ("white", "WHITE-TEXT", "BLACK-TEXT"),
                                     ("system", "SYSTEM-TEXT", "BLACK-TEXT")):
            with self.subTest(mode=mode):
                choose(w.mode_combo, mode)
                self.assertIn(wanted, self.text())
                self.assertNotIn(absent, self.text())
                self.assertFalse(w.second_pane.isVisible() or w.second_pane.editor.toPlainText())
        choose(w.mode_combo, "chronological")
        full = self.text()
        self.assertLess(full.index("BLACK-TEXT"), full.index("SYSTEM-TEXT"))
        self.assertLess(full.index("SYSTEM-TEXT"), full.index("WHITE-TEXT"))

    def test_splitter_handle_changes_and_resize_keeps_both_panes(self):
        w = self.window
        for mode in ("vertical", "horizontal"):
            with self.subTest(mode=mode):
                choose(w.mode_combo, mode)
                w.resize(1000, 700)
                self.app.processEvents()
                before = w.splitter.sizes()
                w.splitter.moveSplitter(before[0] + 60, 1)
                after = w.splitter.sizes()
                self.assertGreater(after[0], before[0])
                self.assertLess(after[1], before[1])
                w.resize(1150, 760)
                self.app.processEvents()
                self.assertTrue(all(value > 100 for value in w.splitter.sizes()))

    def test_navigation_uses_phase_round_and_independent_selection(self):
        w = self.window
        for number in (1, 2, 3):
            for seat in BOTH:
                self.search(scope(seat, phase="配置", number=number), f"P-{seat.value}-{number}")
                self.search(scope(seat, number=number, search=800 + number * 2 + int(seat is LogSeat.WHITE)),
                            f"B-{seat.value}-{number}")
        self.flush()
        w.round_spin.setValue(3)
        self.assertIn("先手 第3手", self.text())
        self.assertEqual(w.phase_combo.currentText(), "対局フェーズ")
        self.assertIn("対局フェーズ5手目／通算17手目", self.text())
        self.assertIn("対局フェーズ6手目／通算18手目", self.text(1))
        self.assertNotIn("B-black-2", self.text())
        choose(w.mode_combo, "horizontal")
        self.assertIn("B-black-3", self.text())
        self.assertIn("B-white-3", self.text(1))
        QTest.mouseClick(w.previous_round, Qt.MouseButton.LeftButton)
        self.assertIn("B-black-2", self.text())
        self.assertIn("B-white-2", self.text(1))
        choose(w.phase_combo, "配置")
        self.assertEqual(w.phase_combo.currentText(), "配置フェーズ")
        self.assertIn("配置フェーズ3手目／通算3手目", self.text())
        self.assertIn("P-white-2", self.text(1))
        QTest.mouseClick(w.sync, Qt.MouseButton.LeftButton)
        choose(w.target_combo, LogSeat.WHITE)
        QTest.mouseClick(w.next_round, Qt.MouseButton.LeftButton)
        self.assertIn("P-black-2", self.text())
        self.assertIn("P-white-3", self.text(1))
        choose(w.target_combo, LogSeat.BLACK)
        self.assertEqual(w.round_spin.value(), 2)
        QTest.mouseClick(w.previous_round, Qt.MouseButton.LeftButton)
        self.assertIn("P-black-1", self.text())
        self.assertIn("P-white-3", self.text(1))
        QTest.mouseClick(w.sync, Qt.MouseButton.LeftButton)
        self.assertIn("P-white-1", self.text(1))
        w.details.setChecked(True)
        self.assertIn("待った世代 4", self.text(1))

    def test_old_match_history_and_engine_names_are_bound_to_searches(self):
        w = self.window
        for seat, engine, swapped in ((LogSeat.BLACK, "<Alpha & Co>", "Beta"), (LogSeat.WHITE, "Beta", "<Alpha & Co>")):
            self.search(scope(seat, name=engine), f"before-{seat.value}")
            self.search(scope(seat, undo=5, search=700 + (seat == LogSeat.WHITE), name=engine), f"undo-{seat.value}")
            self.search(scope(seat, match=6, name=swapped), f"swap-{seat.value}")
        self.flush()
        choose(w.match_combo, (2, 5))
        choose(w.history_combo, 4)
        self.assertIn("before-black", self.text())
        self.assertIn("before-white", self.text(1))
        self.assertNotIn("undo-black", self.text())
        self.assertIn("<Alpha & Co>", w.first_pane.title.text())
        choose(w.history_combo, 5)
        self.assertIn("undo-black", self.text())
        self.assertIn("undo-white", self.text(1))
        choose(w.match_combo, (2, 6))
        QTest.mouseClick(w.jump, Qt.MouseButton.LeftButton)
        self.assertIn("swap-black", self.text())
        self.assertIn("swap-white", self.text(1))
        self.assertIn("Beta", w.first_pane.title.text())
        self.assertIn("<Alpha & Co>", w.second_pane.title.text())
        choose(w.match_combo, None)
        QTest.mouseClick(w.jump, Qt.MouseButton.LeftButton)
        self.search(scope(LogSeat.BLACK, match=7, number=2), "new-match-2")
        self.flush()
        w.round_spin.setValue(2)
        self.assertEqual(w.first_pane.turn.match_id, 6)
        self.assertNotIn("new-match-2", self.text())

    def test_ambiguous_and_missing_searches_never_show_another_turn(self):
        w = self.window
        context = scope(LogSeat.BLACK, roles=(LogSeat.BLACK,))
        self.search(context, "solo")
        self.flush()
        QTest.mouseClick(w.jump, Qt.MouseButton.LeftButton)
        self.assertIn("solo", self.text())
        self.assertIn("人間側", w.second_pane.note.text())
        self.assertFalse(self.text(1))
        w.clear()
        context = scope(LogSeat.BLACK)
        self.search(context, "pending", commit=False)
        self.flush()
        QTest.mouseClick(w.jump, Qt.MouseButton.LeftButton)
        self.assertIn("未開始", w.second_pane.note.text())
        self.assertFalse(self.text(1))
        self.search(replace(context, search_id=context.search_id + 20), "retry")
        self.flush()
        self.assertIn("複数", w.first_pane.note.text())
        self.assertFalse(self.text())
        w.round_spin.setValue(2)
        self.assertIn("確認できません", w.first_pane.note.text())
        self.assertFalse(self.text() or self.text(1))

    def test_direct_selection_reaches_older_search_outside_the_live_tail(self):
        w = self.window
        self.search(scope(LogSeat.BLACK), "EARLY-SEARCH")
        later = scope(LogSeat.BLACK, number=2)
        for start in range(0, 2240, 32):
            for number in range(start, start + 32):
                self.post(LogKind.INFO, f"info depth 8 nodes {number}", later, LogDirection.RECEIVE)
            self.flush()
        self.assertNotIn("EARLY-SEARCH", self.text())
        self.assertLessEqual(w.first_pane.editor.document().blockCount(), w.first_pane.PAGE_ROWS)
        QTest.mouseClick(w.jump, Qt.MouseButton.LeftButton)
        self.assertIn("EARLY-SEARCH", self.text())
        self.assertNotIn("nodes 2239", self.text())

    def test_raw_long_lines_are_accessible_with_horizontal_scroll_wrap_and_pages(self):
        w = self.window
        context = scope(LogSeat.BLACK, roles=(LogSeat.BLACK,))
        self.search(context, "start")
        for n in range(90):
            self.post(LogKind.INFO, f"info marker{n:03} " + "5e5d " * 2250, context, LogDirection.RECEIVE)
            if n % 12 == 11:
                self.flush()
        self.flush()
        QTest.mouseClick(w.jump, Qt.MouseButton.LeftButton)
        pane = w.first_pane
        self.assertIn("marker000", self.text())
        self.assertFalse("marker089" in self.text())
        self.assertTrue(pane.next_page.isVisible())
        self.assertGreater(pane.editor.horizontalScrollBar().maximum(), 0)
        self.assertLessEqual(pane.displayed_bytes, pane.PAGE_BYTES)
        while pane.next_page.isEnabled():
            QTest.mouseClick(pane.next_page, Qt.MouseButton.LeftButton)
        self.assertIn("info marker089 " + "5e5d " * 2250, self.text())
        QTest.mouseClick(w.wrap, Qt.MouseButton.LeftButton)
        self.assertEqual(pane.editor.lineWrapMode(), QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.assertIn("marker089", self.text())

    def test_scroll_stops_one_pane_while_other_pane_follows_and_latest_jumps(self):
        w = self.window
        for n in range(100):
            for seat in BOTH:
                self.post(LogKind.INFO, f"old line {n}", scope(seat))
        self.flush()
        first, second = w.first_pane, w.second_pane
        bar = first.editor.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        bar.triggerAction(QAbstractSlider.SliderAction.SliderToMinimum)
        frozen = self.text()
        self.post(LogKind.INFO, "appended black", scope(LogSeat.BLACK))
        self.post(LogKind.INFO, "appended white", scope(LogSeat.WHITE))
        self.flush()
        self.assertEqual(self.text(), frozen)
        self.assertEqual(bar.value(), bar.minimum())
        self.assertIn("appended white", self.text(1))
        self.assertEqual(second.editor.verticalScrollBar().value(), second.editor.verticalScrollBar().maximum())
        QTest.mouseClick(w.latest, Qt.MouseButton.LeftButton)
        self.assertIn("appended black", self.text())
        self.assertEqual(bar.value(), bar.maximum())
        QTest.mouseClick(w.follow, Qt.MouseButton.LeftButton)
        self.post(LogKind.INFO, "paused white", scope(LogSeat.WHITE))
        self.flush()
        self.assertNotIn("paused white", self.text(1))
        QTest.mouseClick(w.latest, Qt.MouseButton.LeftButton)
        self.assertIn("paused white", self.text(1))

    def test_retention_truncation_and_removal_of_a_viewed_search(self):
        self.window = self.make_window(DebugLogLimits(retained_rows=30, line_bytes=128))
        w = self.window
        context = scope(LogSeat.BLACK, roles=(LogSeat.BLACK,))
        self.search(context, "about-to-expire")
        self.post(LogKind.INFO, "語" * 200, context)
        self.flush()
        QTest.mouseClick(w.jump, Qt.MouseButton.LeftButton)
        self.assertIn("…", self.text())
        self.assertIn("一部が欠落", w.first_pane.note.text())
        self.assertIn("本文の省略", w.log_status.text())
        for number in range(9):
            self.search(scope(LogSeat.BLACK, number=2 + number), f"replacement-{number}")
            self.flush()
        self.assertIn("削除", w.first_pane.note.text())
        self.assertFalse(self.text())
        self.assertIn("保持上限による削除", w.log_status.text())

    def test_recording_off_clear_and_reopen_release_documents_without_new_timer(self):
        w = self.window
        self.search(scope(LogSeat.BLACK), "recorded")
        self.flush()
        QTest.mouseClick(w.recording, Qt.MouseButton.LeftButton)
        self.assertFalse(w._drain_timer.isActive())
        self.search(scope(LogSeat.WHITE), "skip-this")
        self.flush()
        self.assertIn("recorded", self.text())
        self.assertFalse("skip-this" in self.text(1))
        self.assertIn("記録停止中", w.log_status.text())
        QTest.mouseClick(w.jump, Qt.MouseButton.LeftButton)
        self.assertIn("recorded", self.text())
        QTest.mouseClick(w.recording, Qt.MouseButton.LeftButton)
        old_capture = w.inbox.capture_token
        self.post(LogKind.INFO, "previously pending", scope(LogSeat.BLACK))
        QTest.mouseClick(w.clear_button, Qt.MouseButton.LeftButton)
        w.inbox.post(LogKind.INFO, "old capture", scope(LogSeat.BLACK), capture=old_capture)
        self.assertFalse(w.journal.searches() or self.text() or self.text(1) or w.inbox.stats()[0])
        self.search(scope(LogSeat.BLACK), "after-clear")
        self.flush()
        for _ in range(3):
            w.close()
            self.assertEqual((w.first_pane.row_count, w.second_pane.row_count), (0, 0))
            w.show()
            self.assertIn("after-clear", self.text())
            self.assertEqual(w.findChildren(QTimer), [w._drain_timer])
        w.shutdown()
        self.assertFalse(w._drain_timer.isActive())

    def test_standard_palette_applies_to_existing_rows_and_search_headings(self):
        self.search(scope(LogSeat.BLACK), "display")
        self.flush()
        editor = self.window.first_pane.editor
        expected = editor.toPlainText()
        for base, foreground in (("#ffffff", "#161616"), ("#22252b", "#f3f5f6")):
            palette = QPalette()
            palette.setColor(QPalette.ColorRole.Base, QColor(base))
            palette.setColor(QPalette.ColorRole.Text, QColor(foreground))
            self.window.setPalette(palette)
            self.app.processEvents()
            self.assertEqual(editor.palette().color(QPalette.ColorRole.Text), palette.color(QPalette.ColorRole.Text))
            self.assertEqual(editor.palette().color(QPalette.ColorRole.Base), palette.color(QPalette.ColorRole.Base))
            self.assertEqual(editor.toPlainText(), expected)
            self.assertFalse(editor.styleSheet() or editor.isUndoRedoEnabled())


class DebugLogDuringMatchTest(unittest.TestCase):
    def test_debug_navigation_and_recording_do_not_change_pending_move_clock_or_saves(self):
        app = QApplication.instance() or QApplication([])

        def wait_for(predicate):
            self.assertTrue(wait_for_qt(predicate, seconds=7))

        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = QSettings(str(root / "prefs.ini"), QSettings.Format.IniFormat)
            window = MainWindow(kifu_settings=settings)
            game, actions = window.controller, window.file_actions
            debug, match = window.debug_window, game.match_controller
            window.show()
            debug.show()
            timer = ManualTimer()
            now = 0.0
            match._schedule_ai_move = timer.arm
            match._now = lambda: now

            def worker(side, **kwargs):
                mode = "impasse_black" if side == "black" else "impasse_white"
                return AIWorker(side, **kwargs, arguments=("-u", str(FIXTURE), mode),
                                timeouts=EngineTimeouts(stop_ms=250, quit_ms=250))

            try:
                with patch("source.controller.game_controller.AIWorker", worker):
                    game._request_new_game({"black_player": "AI", "white_player": "AI", "black_engine_path": PYTHON,
                                            "white_engine_path": PYTHON, "ai_move_min_ms": 1000,
                                            "time_mode": "main_time", "main_time_min": 1,
                                            "autosave": AutosaveSettings(True, root, interrupted=True)}, contested_position())
                    wait_for(lambda: match.state is GameState.WAIT_AI_MOVE)
                    wait_for(lambda: "着手反映待機" in debug.first_pane.editor.toPlainText())
                    choose(debug.mode_combo, "horizontal")
                    debug.jump.click()
                    self.assertIn("未開始", debug.second_pane.note.text())
                    debug.recording.click()
                    self.assertFalse(debug._drain_timer.isActive())
                    pending = match._pending_ai_move
                    now = pending.due_at
                    timer.active()
                    wait_for(lambda: match.state is GameState.WAIT_AI_MOVE)
                    self.assertEqual(game.match_clock.snapshot_remaining(), {"black": 60_000, "white": 60_000})
                    path = root / "manual.ki2"
                    with patch.object(actions.dialogs, "choose_save", return_value=SaveChoice(str(path), Ki2OutputFormat.ENRICHED)):
                        window.save_kifu_action.trigger()
                    wait_for(lambda: path.exists() and not actions.worker.busy)
                    game.interrupt_match()
                    wait_for(lambda: not game._engines and not actions.saves.busy)
                    self.assertEqual(len(list(root.glob("*.ki2"))), 2)
                    for saved in root.glob("*.ki2"):
                        self.assertEqual(load_ki2(saved).record.moves, (Move("6b", "5b"),))
            finally:
                with patch.object(actions.dialogs, "choose_exit", return_value="wait"):
                    window.close()
                    wait_for(lambda: not window.isVisible() and not game._engines and not actions.saves.busy)
                try:
                    self.assertFalse(debug.isVisible() or debug._drain_timer.isActive())
                    self.assertFalse(list(root.rglob("*.tmp")))
                    app.processEvents()
                finally:
                    destroy_widgets(window, debug)
                    settings.sync()
