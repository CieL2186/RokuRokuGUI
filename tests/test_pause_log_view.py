import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets
from source.debug_log import PAUSE_EVENT_LABELS, DebugLogLimits, LogContext, LogKind, LogSeat
from source.debug_log_export import ExportFormat, ExportScope, ExportSelection
from source.gui.debug_window import DebugWindow
from test_debug_log_view import choose, scope


class PauseLogViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def start(self, limits=DebugLogLimits()):
        self.window = DebugWindow(limits)
        self.window.show()
        self.addCleanup(destroy_widgets, self.window)
        self.addCleanup(self.window.close)
        self.addCleanup(self.window.shutdown)

    def post(self, context, kind, message):
        self.window.inbox.post(kind, message, context)

    def flush(self):
        while self.window.inbox.stats()[0]:
            self.window._drain()
        self.window._render()

    def export(self, path, output_format, selection):
        self.assertTrue(self.window._start_export(path, output_format, selection))
        deadline = time.monotonic() + 5
        while self.window.export_busy and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.002)
        self.assertFalse(self.window.export_busy)
        return path.read_text(encoding="utf-8")

    def test_choose_and_export_a_single_attempt_with_sync_scoped_to_match_and_undo(self):
        self.start()
        w = self.window
        old = scope(LogSeat.BLACK, number=3, search=501)
        resumed = scope(LogSeat.BLACK, number=3, search=512)
        opponent = scope(LogSeat.WHITE, number=3, search=513)
        for context, kind, message in (
            (old, LogKind.SEARCH, "old attempt body"),
            (old, LogKind.SEARCH_CANCELLED_FOR_PAUSE, "old stop"),
            (old, LogKind.BESTMOVE, "discarded stop reply"),
            (resumed, LogKind.SEARCH, "resumed attempt body"),
            (resumed, LogKind.SEARCH_RESTARTED, "resumed go"),
            (opponent, LogKind.SEARCH, "paired opponent"),
            (scope(LogSeat.WHITE, number=3, undo=5, search=514), LogKind.SEARCH, "other undo"),
            (scope(LogSeat.WHITE, number=3, match=6, search=601), LogKind.SEARCH, "other match"),
        ):
            self.post(context, kind, message)
        self.flush()
        self.assertTrue(w.sync.isChecked())
        choose(w.match_combo, (2, 5))
        choose(w.history_combo, 4)
        w.round_spin.setValue(3)
        pane = w.first_pane
        self.assertIn("複数", pane.note.text())
        self.assertFalse(pane.editor.toPlainText())
        self.assertIn("paired opponent", w.second_pane.editor.toPlainText())
        self.assertNotIn("other", w.second_pane.editor.toPlainText())
        self.assertEqual((pane.turn.match_id, pane.turn.undo_generation, pane.turn.seat_ply), (5, 4, 3))
        self.assertEqual((w.second_pane.turn.match_id, w.second_pane.turn.undo_generation), (5, 4))
        self.assertIn("一時停止による取消", pane.search_combo.itemText(1))
        self.assertIn("再開後の探索", pane.search_combo.itemText(2))
        with TemporaryDirectory() as folder:
            choose(pane.search_combo, old.search_key)
            self.assertIn("discarded stop reply", pane.editor.toPlainText())
            self.assertNotIn("resumed attempt body", pane.editor.toPlainText())
            choices = [entry.search for _, entry in w._export_choices()
                       if entry is not None and entry.scope is ExportScope.SEARCH]
            self.assertCountEqual(choices, [old.search_key, opponent.search_key])
            text = self.export(Path(folder) / "old.txt", ExportFormat.TEXT,
                               ExportSelection(ExportScope.SEARCH, search=old.search_key))
            self.assertIn("一時停止による取消", text)
            self.assertNotIn("resumed go", text)
            choose(pane.search_combo, resumed.search_key)
            self.assertIn("resumed attempt body", pane.editor.toPlainText())
            self.assertNotIn("old stop", pane.editor.toPlainText())
            lines = self.export(Path(folder) / "resumed.jsonl", ExportFormat.JSON_LINES,
                                ExportSelection(ExportScope.SEARCH, search=resumed.search_key))
            header, *entries = map(json.loads, lines.splitlines())
            self.assertEqual((header["format"], header["version"]), ("rokuroku-debug-log", 1))
            self.assertEqual({entry["context"]["search_id"] for entry in entries}, {resumed.search_id})
            self.assertEqual({entry["kind"] for entry in entries}, {"search", "search_restarted"})
        choose(w.history_combo, 5)
        self.assertEqual(pane.search_combo.count(), 0)
        self.assertIn("other undo", w.second_pane.editor.toPlainText())
        choose(w.match_combo, (2, 6))
        w.jump.click()
        self.assertIn("other match", w.second_pane.editor.toPlainText())
        self.assertNotIn("other undo", w.second_pane.editor.toPlainText())

    def test_evicted_attempts_are_removed_from_selection_and_export(self):
        self.start(DebugLogLimits(retained_rows=9, index_rows=4))
        w = self.window
        old = scope(LogSeat.BLACK, search=501)
        resumed = scope(LogSeat.BLACK, search=502)
        for context, kind in ((old, LogKind.SEARCH), (old, LogKind.SEARCH_CANCELLED_FOR_PAUSE),
                              (resumed, LogKind.SEARCH), (resumed, LogKind.SEARCH_RESTARTED)):
            self.post(context, kind, kind.value)
        self.flush()
        w.jump.click()
        pane = w.first_pane
        choose(pane.search_combo, old.search_key)
        self.assertIsNotNone(pane.page_token)
        self.post(resumed, LogKind.AI_WAIT_PAUSED, "waiting paused")
        self.post(resumed, LogKind.AI_WAIT_RESUMED, "waiting resumed")
        self.flush()
        self.assertEqual(pane.search_combo.findData(old.search_key), -1)
        self.assertIsNone(pane.search_combo.currentData())
        self.assertFalse(pane.editor.toPlainText())
        self.assertFalse(any(option and option.search == old.search_key for _, option in w._export_choices()))
        choose(pane.search_combo, resumed.search_key)
        self.assertIn("waiting resumed", pane.editor.toPlainText())
        w.clear()
        self.assertEqual(pane.search_combo.count(), 0)

    def test_v1_export_includes_new_and_old_event_kinds(self):
        self.start()
        for kind in (*PAUSE_EVENT_LABELS, LogKind.SYSTEM, LogKind.ERROR):
            self.post(LogContext(), kind, kind.value)
        self.flush()
        with TemporaryDirectory() as folder:
            root = Path(folder)
            selection = ExportSelection(ExportScope.ALL)
            text = self.export(root / "all.txt", ExportFormat.TEXT, selection)
            for label in PAUSE_EVENT_LABELS.values():
                self.assertIn(label, text)
            lines = self.export(root / "all.jsonl", ExportFormat.JSON_LINES, selection)
            metadata, *rows = map(json.loads, lines.splitlines())
            self.assertEqual((metadata["format"], metadata["version"]), ("rokuroku-debug-log", 1))
            self.assertEqual({row["kind"] for row in rows}, {kind.value for kind in PAUSE_EVENT_LABELS} | {"system", "error"})
