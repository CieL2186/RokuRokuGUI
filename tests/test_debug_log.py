from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import unittest
from unittest.mock import patch

from source.debug_log import (
    DebugLogBook, DebugLogInbox, DebugLogLimits, LogContext, LogDirection,
    LogEngine, LogKind, LogLoss, LogSeat, TurnLogState,
)


class DebugLogTest(unittest.TestCase):
    def setUp(self):
        self.limits = DebugLogLimits(waiting_rows=64, waiting_bytes=2048, retained_rows=32,
                                    retained_bytes=2048, line_bytes=96, drain_bytes=128)
        self.inbox = DebugLogInbox(self.limits)
        self.book = DebugLogBook(self.limits)
        self.black = LogContext(LogSeat.BLACK, series_id=1, match_id=2, search_id=3, turn_id=4,
                                revision=5, undo_generation=0, phase="配置", seat_ply=1,
                                ai_seats=(LogSeat.BLACK,), engine=LogEngine(1, "black"))
        self.white = replace(self.black, seat=LogSeat.WHITE, search_id=4, engine=LogEngine(2, "white"))

    def drain(self):
        while self.inbox.stats()[0]:
            self.assertTrue(self.book.drain(self.inbox))

    def test_waiting_bounds_both_active_seats_and_important_events(self):
        barrier = Barrier(2)

        def flood(context):
            barrier.wait()
            self.inbox.post(LogKind.SEARCH, "start", context)
            for _ in range(3000):
                self.inbox.post(LogKind.INFO, "x" * 60, context, LogDirection.RECEIVE)
            self.inbox.post(LogKind.BESTMOVE, "bestmove K*1a", context)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(flood, (self.black, self.white)))
        self.inbox.post(LogKind.SYSTEM, "対局開始", LogContext())
        rows, size, losses = self.inbox.stats()
        self.assertLessEqual(rows, self.limits.waiting_rows)
        self.assertLessEqual(size, self.limits.waiting_bytes)
        self.assertGreater(losses[LogLoss.WAITING, LogSeat.BLACK, LogKind.INFO], 0)
        self.assertGreater(losses[LogLoss.WAITING, LogSeat.WHITE, LogKind.INFO], 0)
        self.assertEqual(losses[LogLoss.WAITING, LogSeat.BLACK, LogKind.SEARCH], 0)
        self.assertEqual(losses[LogLoss.WAITING, LogSeat.WHITE, LogKind.BESTMOVE], 0)
        sequences = []
        while (entry := self.inbox.take(self.limits.line_bytes)) is not None:
            sequences.append(entry.sequence)
        self.assertEqual(sequences, sorted(set(sequences)))
        self.assertEqual(len(sequences), rows)

    def test_important_reservation_and_history_can_lose_rows_explicitly(self):
        for _ in range(100):
            self.inbox.post(LogKind.INFO, "info", self.black)
        for number in range(8):
            self.inbox.post(LogKind.SEARCH, "", replace(self.black, search_id=number))
        self.drain()
        self.assertEqual(sum(entry.kind == LogKind.SEARCH for entry in self.book.entries()), 8)
        self.assertEqual(self.book.losses[LogLoss.RETENTION, LogSeat.BLACK, LogKind.SEARCH], 0)
        self.assertGreater(self.book.losses[LogLoss.RETENTION, LogSeat.BLACK, LogKind.INFO], 0)
        self.inbox.clear()
        self.book.clear()
        for number in range(40):
            self.inbox.post(LogKind.SEARCH, "", replace(self.black, search_id=number))
        self.inbox.post(LogKind.BESTMOVE, "bestmove K*1a", self.white)
        self.inbox.post(LogKind.SYSTEM, "error", LogContext())
        self.drain()
        entries = tuple(self.book.entries())
        self.assertGreater(self.inbox.stats()[2][LogLoss.WAITING, LogSeat.BLACK, LogKind.SEARCH], 0)
        self.assertGreater(self.book.losses[LogLoss.RETENTION, LogSeat.BLACK, LogKind.SEARCH], 0)
        self.assertIn(LogKind.BESTMOVE, [entry.kind for entry in entries])
        self.assertIn(LogKind.SYSTEM, [entry.kind for entry in entries])
        self.assertEqual(self.book.turn_logs(self.black.turn_key)[0], TurnLogState.AVAILABLE)

    def test_waiting_row_count_and_history_bytes_are_independent_of_text_length(self):
        for _ in range(200):
            self.inbox.post(LogKind.INFO, "", self.black)
        rows, size, losses = self.inbox.stats()
        self.assertLessEqual(rows, self.limits.waiting_rows)
        self.assertEqual(size, 0)
        self.assertEqual(rows + losses[LogLoss.WAITING, LogSeat.BLACK, LogKind.INFO], 200)
        self.drain()
        for _ in range(400):
            # Drain as we go to exercise the history bound independently of ingress.
            self.inbox.post(LogKind.INFO, "駒" * 50, self.black)
            self.drain()
        retained, size = self.book.size
        self.assertLessEqual(retained, self.limits.retained_rows)
        self.assertLessEqual(size, self.limits.retained_bytes)
        self.assertGreater(self.book.losses[LogLoss.RETENTION, LogSeat.BLACK, LogKind.INFO], 0)
        for entry in self.book.entries():
            self.assertLessEqual(entry.text_bytes, self.limits.line_bytes)
            self.assertEqual(len(entry.text.encode("utf-8")), entry.text_bytes)
            self.assertTrue(entry.truncated)

    def test_drain_enforces_row_byte_and_time_budgets(self):
        limits = replace(self.limits, drain_rows=3)
        inbox, book = DebugLogInbox(limits), DebugLogBook(limits)
        for _ in range(8):
            inbox.post(LogKind.INFO, "x" * 60, self.black)
        self.assertEqual(len(book.drain(inbox)), 2)
        for _ in range(8):
            inbox.post(LogKind.INFO, "", self.white)
        self.assertEqual(len(book.drain(inbox)), 2)
        self.assertEqual(len(book.drain(inbox)), 2)
        self.assertEqual(len(book.drain(inbox)), 3)
        with patch("source.debug_log.perf_counter_ns", side_effect=(0, 4_000_000)):
            self.assertEqual(len(book.drain(inbox)), 1)
        self.assertGreater(inbox.stats()[0], 0)

    def test_search_index_limits_and_explicit_missing_states(self):
        for index_rows, index_bytes in ((1, 20_000), (100, 400)):
            with self.subTest(index_rows=index_rows):
                limits = replace(self.limits, index_rows=index_rows, index_bytes=index_bytes)
                inbox, book = DebugLogInbox(limits), DebugLogBook(limits)
                for context in (self.black, replace(self.black, search_id=12, seat_ply=2)):
                    inbox.post(LogKind.SEARCH, "start", context)
                    book.drain(inbox)
                self.assertEqual(len(book.searches()), 1)
                self.assertLessEqual(book.index_bytes, index_bytes)
                state, (recovered,) = book.turn_logs(self.black.turn_key)
                self.assertIs(state, TurnLogState.AVAILABLE)
                self.assertEqual(recovered.context.search_key, self.black.search_key)
                self.assertEqual(recovered.rows, 1)
                self.assertGreater(book.losses[LogLoss.INDEX, LogSeat.BLACK, LogKind.SEARCH], 0)

        self.inbox.post(LogKind.SEARCH, "start", self.black)
        self.drain()
        for number in range(30):
            self.inbox.post(LogKind.SEARCH, "start", replace(self.black, search_id=10 + number,
                                                         seat_ply=10 + number))
            self.drain()
        self.assertEqual(self.book.turn_logs(self.black.turn_key)[0], TurnLogState.EVICTED)
        self.assertEqual(self.book.turn_logs(self.white.turn_key)[0], TurnLogState.HUMAN)
        unknown = replace(self.black.turn_key, match_id=0)
        self.assertEqual(self.book.turn_logs(unknown)[0], TurnLogState.UNKNOWN)
        ended = replace(self.black, seat=LogSeat.SYSTEM, search_id=None, max_search_phase_ply=20)
        self.inbox.post(LogKind.MATCH_END, "end", ended)
        self.drain()
        next_round = replace(self.black.turn_key, seat_ply=100)
        self.assertEqual(self.book.turn_logs(next_round)[0], TurnLogState.NOT_STARTED)

    def test_group_boundaries_identify_reexploration_and_partially_retained_search(self):
        self.book = DebugLogBook(replace(self.limits, retained_rows=5))
        for kind, context, stamp in (
            (LogKind.SEARCH, self.black, 10), (LogKind.INFO, self.black, 11),
            (LogKind.CANCELLED, self.black, 14), (LogKind.ACCEPTED, self.black, 13),
            (LogKind.SEARCH, replace(self.black, search_id=5, turn_id=8, undo_generation=1), 15),
        ):
            self.inbox.post(kind, "x", context, observed_ns=stamp)
            self.drain()
        first, second = self.book.searches()
        self.assertEqual(first.latest_boundary, LogKind.CANCELLED)
        self.assertTrue(first.partial)
        self.assertFalse(first.start_observed)
        self.assertEqual(second.context.undo_generation, 1)
        self.assertNotEqual(first.context.search_key, second.context.search_key)
        self.assertNotEqual(first.context.turn_key, second.context.turn_key)

    def test_off_clear_and_close_invalidate_queued_posts_without_formatting_when_off(self):
        self.inbox.post(LogKind.INFO, "pending", self.black)
        self.inbox.set_enabled(False)
        with patch("source.debug_log._bounded_utf8", side_effect=AssertionError("recording off")):
            self.inbox.post(LogKind.INFO, "skipped", self.black)
        rows, size, losses = self.inbox.stats()
        self.assertEqual((rows, size), (0, 0))
        self.assertEqual(losses[LogLoss.DISABLED, LogSeat.BLACK, LogKind.INFO], 1)
        self.inbox.set_enabled(True)
        self.inbox.post(LogKind.INFO, "再開\r\n次\u2028行", self.black)
        entry, = self.book.drain(self.inbox)
        self.assertNotIn("\n", entry.text)
        self.assertNotIn("\u2028", entry.text)
        old_capture = self.inbox.capture_token
        self.inbox.clear()
        self.inbox.post(LogKind.INFO, "既に受信した行", self.black, capture=old_capture)
        self.assertEqual(self.inbox.stats()[0], 0)
        self.book.clear()
        self.assertEqual(self.book.size, (0, 0))
        self.assertFalse(self.book.searches() or self.inbox.stats()[2])
        self.inbox.close()
        self.inbox.set_enabled(True)
        self.assertFalse(self.inbox.enabled)
