from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from source.debug_log import (
    DebugLogBook, DebugLogInbox, DebugLogLimits, LogContext, LogDirection, LogEngine, LogKind, LogSeat, TurnLogState,
)
from source.debug_log_export import (
    ExportFormat, ExportScope, ExportSelection, LogExportCancelled, LogExportError, capture_export, export_destination,
    inspect_destination, save_debug_log,
)


UTC = 1_800_000_000_123_456_789
ALL = ExportSelection(ExportScope.ALL)


class DebugLogExportTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.inbox = DebugLogInbox()
        self.book = DebugLogBook()
        self.black = LogContext(LogSeat.BLACK, series_id=1, match_id=5, search_id=20,
                                engine=LogEngine(2, "sample.exe", "実験 <A&B>", "作者", "v1"),
                                turn_id=4, revision=8, undo_generation=3, phase="対局", confirmed_plies=12,
                                target_ply=13, phase_ply=1, seat_ply=1, ai_seats=(LogSeat.BLACK, LogSeat.WHITE))
        self.swapped = replace(self.black, seat=LogSeat.WHITE, match_id=6, search_id=24,
                               engine=replace(self.black.engine, generation=5))
        self.system = LogContext(series_id=1, match_id=5, phase="対局")

    def log(self, kind, text, context, direction=LogDirection.INTERNAL):
        self.inbox.post(kind, text, context, direction, observed_ns=456, utc_ns=UTC)
        self.book.drain(self.inbox)

    def sample(self):
        self.log(LogKind.SEARCH, "探索開始", self.black)
        self.log(LogKind.BESTMOVE, "bestmove 3e3d\t", self.swapped, LogDirection.RECEIVE)
        self.log(LogKind.SYSTEM, "保存 <未>&\n続き", self.system)
        self.log(LogKind.INFO, "info score cp 38 pv 3e3d", self.black, LogDirection.RECEIVE)
        self.log(LogKind.ACCEPTED, "3e3d", self.black)
        self.log(LogKind.WAITING, "3e3d", self.black)
        self.log(LogKind.CANCELLED, "3e3d", self.black)
        self.log(LogKind.ERROR, "途中終了", self.swapped)
        self.log(LogKind.COMMITTED, "3e3d", self.swapped)

    def save(self, output=ExportFormat.JSON_LINES, selection=ALL, snapshot=None):
        path = self.directory / f"saved.{output.value}"
        with patch("source.debug_log_export.time_ns", return_value=UTC):
            capture = snapshot or capture_export(self.book, self.inbox, selection)
            result = save_debug_log(capture, path, output, None, lambda: False)
        self.assertEqual(result.bytes_written, path.stat().st_size)
        return path

    def test_json_lines_order_metadata_and_match_seat_search_system_filters(self):
        self.sample()
        cases = (
            (ALL, list(range(1, 10))),
            (ExportSelection(ExportScope.MATCH, match=(1, 5)), [1, 3, 4, 5, 6, 7]),
            (ExportSelection(ExportScope.SEAT, seat=LogSeat.BLACK), [1, 4, 5, 6, 7]),
            (ExportSelection(ExportScope.SEAT, seat=LogSeat.WHITE), [2, 8, 9]),
            (ExportSelection(ExportScope.SEAT, seat=LogSeat.SYSTEM), [3]),
            (ExportSelection(ExportScope.SEARCH, search=self.swapped.search_key), [2, 8, 9]),
        )
        for index, (selection, sequences) in enumerate(cases):
            with self.subTest(selection=selection):
                path = self.directory / f"case-{index}.jsonl"
                snapshot = capture_export(self.book, self.inbox, selection)
                save_debug_log(snapshot, path, ExportFormat.JSON_LINES, None, lambda: False)
                meta, *logs = map(json.loads, path.read_text(encoding="utf-8").splitlines())
                self.assertEqual((meta["type"], meta["format"], meta["version"]), ("metadata", "rokuroku-debug-log", 1))
                self.assertEqual(meta["selection"], selection.metadata())
                self.assertEqual(meta["retained_range"]["rows"], 9)
                self.assertEqual(meta["exported_range"]["rows"], len(sequences))
                self.assertIsNone(meta["losses"]["selected_range_counts"])
                self.assertEqual([item["sequence"] for item in logs], sequences)
                self.assertTrue(all(row["utc_ns"] == UTC and row["monotonic_ns"] == 456 for row in logs))
        meta, *logs = map(json.loads, (self.directory / "case-0.jsonl").read_text(encoding="utf-8").splitlines())
        self.assertEqual((logs[0]["kind"], logs[0]["direction"], logs[0]["text"]), ("search", "", "探索開始"))
        self.assertEqual(logs[0]["context"], {
            "series_id": 1, "match_id": 5, "search_id": 20, "turn_id": 4, "revision": 8, "undo_generation": 3,
            "phase": "対局", "confirmed_plies": 12, "target_ply": 13, "phase_ply": 1, "seat_ply": 1,
            "max_search_phase_ply": None, "seat": "black", "ai_seats": ["black", "white"],
            "engine": {"generation": 2, "executable": "sample.exe", "name": "実験 <A&B>", "author": "作者", "version": "v1"},
        })
        self.assertEqual(logs[1]["context"]["seat"], "white")
        self.assertEqual(logs[1]["context"]["engine"]["generation"], 5)
        self.assertEqual(logs[1]["text"], "bestmove 3e3d\t")
        self.assertEqual(logs[2]["text"], "保存 <未>&␊続き")

    def test_text_format_exact_headers_usual_events_and_interleaved_sequence(self):
        self.sample()
        self.log(LogKind.SYSTEM, "配置を開始", replace(self.system, match_id=7, phase="配置"))
        text = self.save(ExportFormat.TEXT).read_text(encoding="utf-8")
        start = (
            "RokuRokuGUI デバッグログ (rokuroku-debug-log v1)\n"
            "保存日時 UTC 2027-01-15T08:00:00.123456789Z ／ 取得日時 UTC 2027-01-15T08:00:00.123456789Z\n"
            "保存対象 保持中の全ログ ／ 順序 ログ連番\n"
        )
        self.assertTrue(text.startswith(start), text)
        self.assertIn("── 先手 第1手 ／ 対局フェーズ1手目・通算13手目 ／ 実験 <A&B> ／ 探索 20・待った世代 3 ──", text)
        self.assertIn("2027-01-15T08:00:00.123456789Z #2 [後手 / 実験 <A&B>] < bestmove 3e3d\t", text)
        self.assertEqual([int(line.split(" #", 1)[1].split(" ", 1)[0]) for line in text.splitlines() if " #" in line],
                         list(range(1, 11)))
        for phrase in ("保存 <未>&␊続き", "合法受理 3e3d", "着手反映待機 3e3d", "着手確定 3e3d", "取消 3e3d",
                       "異常 途中終了", "シリーズ 1 ／ 対局 7 ／ 配置フェーズ"):
            self.assertIn(phrase, text)

    def test_snapshot_excludes_pending_and_later_logs_survives_clear_and_recording_off(self):
        self.log(LogKind.INFO, "保持済み", self.black)
        self.inbox.post(LogKind.INFO, "未取り込み", self.black)
        snapshot = capture_export(self.book, self.inbox, ALL)
        self.inbox.set_enabled(False)
        self.book.clear()
        self.inbox.clear()
        self.inbox.set_enabled(True)
        self.log(LogKind.INFO, "消去後", self.black)
        path = self.save(snapshot=snapshot)
        meta, row = map(json.loads, path.read_text(encoding="utf-8").splitlines())
        self.assertEqual(meta["waiting_rows_excluded"], 1)
        self.assertEqual(row["text"], "保持済み")

    def test_export_uses_shared_history_beyond_one_display_document(self):
        for number in range(2_500):
            self.log(LogKind.INFO, f"本文 {number} " + "x" * 280, self.black)
        path = self.save()
        with path.open(encoding="utf-8") as stream:
            meta = json.loads(next(stream))
            first = json.loads(next(stream))
            rows = [json.loads(line)["sequence"] for line in stream]
        self.assertEqual(meta["exported_range"]["rows"], 2_500)
        self.assertGreater(meta["exported_range"]["text_bytes"], 512 * 1024)
        self.assertEqual((first["sequence"], rows[-1]), (1, 2_500))

    def test_loss_counts_are_global_and_unicode_line_limit_is_marked(self):
        limits = DebugLogLimits(waiting_rows=12, retained_rows=15, line_bytes=128)
        self.inbox, self.book = DebugLogInbox(limits), DebugLogBook(limits)
        for _ in range(50):
            self.inbox.post(LogKind.INFO, "特" * 120, self.black)
        self.book.drain(self.inbox)
        self.log(LogKind.INFO, "特" * 120, self.swapped)
        selection = ExportSelection(ExportScope.SEAT, seat=LogSeat.WHITE)
        meta, row = map(json.loads, self.save(selection=selection).read_text(encoding="utf-8").splitlines())
        self.assertEqual(meta["losses"]["scope"], "shared_log_since_clear")
        self.assertTrue(any(loss["cause"] == "waiting" and loss["seat"] == "black" for loss in meta["losses"]["counts"]))
        self.assertTrue(row["truncated"])
        self.assertTrue(row["text"].endswith("…"))
        (self.directory / "saved.jsonl").unlink()
        text = self.save(ExportFormat.TEXT, selection).read_text(encoding="utf-8")
        self.assertIn("取り込み待ち超過 ／ 先手", text)
        self.assertIn("[本文省略]", text)

    def test_retention_shrink_preserves_metadata_and_growth_never_revives_rows(self):
        first = self.black.turn_key
        self.log(LogKind.SEARCH, "first search", self.black)
        for i in range(45):
            self.log(LogKind.SEARCH, str(i), replace(self.black, search_id=100 + i, seat_ply=2 + i))
        before = self.book.size[0]
        self.book.set_retained_rows(20)
        retained = tuple(self.book.entries())
        self.assertLessEqual(len(retained), 20)
        self.assertLess(len(retained), before)
        self.assertEqual(self.book.turn_logs(first)[0], TurnLogState.EVICTED)
        self.assertTrue(all(group.rows in (0, 1) for group in self.book.searches()))
        self.assertEqual(sum(group.rows for group in self.book.searches()), len(retained))
        self.book.set_retained_rows(50_000)
        self.assertEqual(tuple(self.book.entries()), retained)
        self.assertEqual(self.book.limits.retained_bytes, 8 * 1024 * 1024)

    def test_unapproved_and_approved_but_changed_destinations_are_preserved(self):
        self.sample()
        snap = capture_export(self.book, self.inbox, ALL)
        path = self.directory / "out.txt"
        path.write_bytes(b"approval candidate")
        with self.assertRaisesRegex(LogExportError, "保存先が変更"):
            save_debug_log(snap, path, ExportFormat.TEXT, None, lambda: False)
        approved = inspect_destination(path, lambda: False)
        with patch("source.debug_log_export.os.fsync", side_effect=lambda _fd: path.write_bytes(b"changed after approval")):
            with self.assertRaisesRegex(LogExportError, "上書き対象が変更"):
                save_debug_log(snap, path, ExportFormat.TEXT, approved, lambda: False)
        self.assertEqual(path.read_bytes(), b"changed after approval")
        self.assertFalse(list(self.directory.glob("*.tmp")))

    def test_publish_race_for_absent_target_uses_no_overwrite(self):
        self.sample()
        path = self.directory / "out.txt"
        with patch("source.debug_log_export.os.fsync", side_effect=lambda _fd: path.write_bytes(b"racer")):
            with self.assertRaisesRegex(LogExportError, "公開できません"):
                save_debug_log(capture_export(self.book, self.inbox, ALL), path, ExportFormat.TEXT, None, lambda: False)
        self.assertEqual(path.read_bytes(), b"racer")
        self.assertFalse(list(self.directory.glob("*.tmp")))

    def test_failure_and_prepublication_cancellation_preserve_existing_file(self):
        self.sample()
        snap = capture_export(self.book, self.inbox, ALL)
        path = self.directory / "out.txt"
        path.write_bytes(b"old")
        approved = inspect_destination(path, lambda: False)
        with patch("source.debug_log_export.os.fsync", side_effect=OSError("diagnostic write error")):
            with self.assertRaisesRegex(LogExportError, "書き込み.*diagnostic write error"):
                save_debug_log(snap, path, ExportFormat.TEXT, approved, lambda: False)
        self.assertEqual(path.read_bytes(), b"old")
        cancel = Event()
        with patch("source.debug_log_export.os.fsync", side_effect=lambda _fd: cancel.set()):
            with self.assertRaises(LogExportCancelled):
                save_debug_log(snap, path, ExportFormat.TEXT, approved, cancel.is_set)
        self.assertEqual(path.read_bytes(), b"old")
        self.assertFalse(list(self.directory.glob("*.tmp")))

    def test_cancel_after_publication_is_success_and_empty_target_writes_nothing(self):
        self.sample()
        path = self.directory / "out.txt"
        path.write_bytes(b"old")
        approved = inspect_destination(path, lambda: False)
        cancel = Event()
        replace_real = os.replace

        def replace_then_cancel(source, target):
            replace_real(source, target)
            cancel.set()

        with patch("source.debug_log_export.os.replace", side_effect=replace_then_cancel):
            result = save_debug_log(capture_export(self.book, self.inbox, ALL), path, ExportFormat.TEXT, approved, cancel.is_set)
        self.assertTrue(cancel.is_set())
        self.assertEqual(result.rows, 9)
        self.assertIn("保存日時", path.read_text(encoding="utf-8"))
        new_file = self.directory / "empty.txt"
        empty = capture_export(self.book, self.inbox, ExportSelection(ExportScope.MATCH, match=(1, 100)))
        with self.assertRaisesRegex(LogExportError, "保持ログがありません"):
            save_debug_log(empty, new_file, ExportFormat.TEXT, None, lambda: False)
        self.assertFalse(new_file.exists() or list(self.directory.glob("*.tmp")))
        self.assertEqual(export_destination(Path("kifu.ki2"), ExportFormat.TEXT), Path("kifu.ki2.txt"))
