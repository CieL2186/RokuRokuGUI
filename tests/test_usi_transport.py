"""Qt-independent transport tests with the same USI child fixtures as AIWorker."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from source.core.position import Position
from source.engine.search_info import SearchContext, SearchEngine, SearchPosition
from source.engine.search_limits import SearchMode, SearchSettings, build_search_limits
from source.engine.usi_parser import ExperimentalWDLSource, USIIdentity, WDLKind, move_from_usi
from source.engine.usi_transport import Kind, SearchKey, State, Timeouts, UsiTransport


FIXTURES = Path(__file__).parent / "fixtures"
SHOW = "setoption name RokuRokuShowWDL value true"


class UsiTransportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.log = self.root / "commands.txt"
        self.events = []

    def open(self, *args, executable=sys.executable, timeouts=Timeouts(initialization_ms=3000, stop_ms=300, quit_ms=300)):
        self.engine = UsiTransport(executable, args, timeouts=timeouts)
        self.addCleanup(self.cleanup, self.engine)
        self.engine.start()

    def cleanup(self, engine):
        engine.close()
        self.assertTrue(engine.join(5))
        self.assertFalse(any(t.name.startswith(f"usi-{engine.generation}-") for t in threading.enumerate()))

    def until(self, kind):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            for event in self.engine.poll():
                self.events.append(event)
            matches = [e for e in self.events if e.kind is kind]
            if matches:
                return matches[-1]
            if kind not in (Kind.ERROR, Kind.FINISHED) and any(e.kind is Kind.ERROR for e in self.events):
                self.fail(str(self.events[-1]))
            time.sleep(.001)
        self.fail(f"Missing {kind}: {self.engine.state}, {[event.kind for event in self.events]}")

    def ready(self, mode="normal", *, info=False, options=()):
        fixture = FIXTURES / ("search_info_engine.py" if info else "usi_engine.py")
        extra = (str(self.root / "gate"), str(self.log)) if info else ()
        self.open("-u", str(fixture), mode, *extra)
        self.until(Kind.USI_OK)
        self.engine.initialize(options)
        self.until(Kind.READY)

    def search(self, number=1, go="go depth 2", moves=(), **kwargs):
        key = SearchKey(self.engine.generation, 17, number)
        board = Position()
        for move in moves:
            self.assertTrue(board.do_move(move_from_usi(move)))
        context = SearchContext(number, SearchEngine(key.generation, USIIdentity()),
                                SearchPosition.capture(board), len(moves), phase_ply=len(moves) + 1)
        position = "position startpos" + (" moves " + " ".join(moves) if moves else "")
        self.engine.search(key, context, position, go, **kwargs)
        return key

    def finish(self, result=None):
        self.engine.close(result)
        self.assertTrue(self.engine.join(5))
        self.events.extend(self.engine.poll())
        self.assertEqual(self.events[-1].kind, Kind.FINISHED)
        self.assertEqual(sum(e.kind is Kind.FINISHED for e in self.events), 1)
        return self.events[-1]

    def test_handshake_and_three_limits_reuse_one_process(self):
        self.ready("wdl", info=True, options=(SHOW,))
        self.assertIn("option name RokuRokuShowWDL type check default false",
                      self.until(Kind.USI_OK).declarations)
        commands = ["usi", SHOW, "isready", "usinewgame"]
        for i, (mode, value) in enumerate(((SearchMode.MOVETIME, 500), (SearchMode.DEPTH, 2),
                                           (SearchMode.NODES, 12000)), 1):
            go, timeout, _ = build_search_limits(None, "black", SearchSettings(mode, value))
            key = self.search(i, go, timeout_ms=timeout, wdl_enabled=True)
            deadline = time.monotonic() + 5
            while self.engine.state is State.SEARCHING and time.monotonic() < deadline:
                time.sleep(.001)
            batch = self.engine.poll()
            self.events.extend(batch)
            self.assertEqual([e.kind for e in batch], [Kind.GO, Kind.INFO, Kind.BESTMOVE])
            self.assertTrue(all(e.key == key for e in batch))
            self.assertLessEqual(batch[0].at_ns, batch[-1].at_ns)
            result = batch[-1].update
            self.assertEqual([c.rank for c in result.snapshot.candidates], [1, 2])
            sample = result.snapshot.candidates[0].latest_pair
            self.assertEqual(sample.info.pv[0], result.reply.move.to_usi())
            self.assertEqual(sample.info.wdl.win, 650)
            self.assertIsNotNone(sample.black_score)
            commands.extend(("position startpos", go))
        self.assertEqual(self.finish("win").exit_code, 0)
        self.assertEqual(self.log.read_text().splitlines(), commands + ["gameover win", "quit"])
        self.assertEqual(len({e.pid for e in self.events}), 1)

    def test_stop_discards_old_reply_and_rejects_stale_stop(self):
        self.ready("hold")
        old = self.search(go="go infinite")
        self.until(Kind.GO)
        self.assertTrue(self.engine.stop(old))
        self.assertFalse(self.engine.stop(old))
        self.assertEqual(self.until(Kind.STOPPED).key, old)
        self.assertFalse(any(e.kind is Kind.BESTMOVE for e in self.events))
        new = self.search(2)
        self.assertFalse(self.engine.stop(old))
        self.assertEqual(self.until(Kind.BESTMOVE).key, new)
        self.finish()
        self.assertIn("bestmove K*1f", self.engine.stderr_tail())

    def test_cancel_before_writer_finishes_and_close_are_idempotent(self):
        self.ready("hold")
        self.search(go="go infinite")
        self.engine.close()
        self.engine.close()
        self.assertEqual(self.finish().exit_code, 0)
        self.assertFalse(any(e.kind in (Kind.ERROR, Kind.BESTMOVE) for e in self.events))
        self.assertEqual(sum(e.kind is Kind.STOPPED for e in self.events), 1)

    def test_wrong_generation_duplicate_and_command_injection(self):
        self.ready()
        key = self.search()
        result = self.until(Kind.BESTMOVE)
        with self.assertRaises(ValueError):
            self.engine.search(key, result.update.snapshot.context, "position startpos", "go depth 2")
        with self.assertRaises(ValueError):
            self.engine.search(SearchKey(key.generation+1, 17, 1), result.update.snapshot.context,
                               "position startpos", "go depth 2")
        with self.assertRaises(ValueError):
            self.search(2, "go depth 2\nquit")
        self.assertEqual(self.engine.state, State.READY)

    def test_missing_executable(self):
        self.open(executable=str(self.root / "absent.exe"))
        self.assertIn("FailedToStart", self.until(Kind.ERROR).text)
        self.assertIsNone(self.finish().pid)

    def test_no_handshake(self):
        self.open("-u", str(FIXTURES / "usi_engine.py"), "no_usi",
                  timeouts=Timeouts(initialization_ms=300, quit_ms=300))
        self.assertIn("WAIT_USI_OK", self.until(Kind.ERROR).text)
        self.finish()

    def test_search_timeout_and_unresponsive_stop(self):
        self.ready("no_stop")
        self.search(timeout_ms=200)
        self.assertIn("SEARCHING", self.until(Kind.ERROR).text)
        self.finish()
        self.assertEqual(sum(e.kind is Kind.ERROR for e in self.events), 1)
        self.assertFalse(any(e.kind is Kind.BESTMOVE for e in self.events))

    def test_crash_and_invalid_reply(self):
        for mode in ("crash", "invalid"):
            with self.subTest(mode=mode):
                self.events.clear()
                self.ready(mode)
                key = self.search()
                self.assertEqual(self.until(Kind.ERROR).key, key)
                end = self.finish()
                self.assertEqual(end.exit_code, 7 if mode == "crash" else 0)
                self.assertFalse(any(e.kind is Kind.BESTMOVE for e in self.events))

    def test_forced_exit_after_ignored_quit(self):
        self.ready("ignore_quit")
        self.assertNotEqual(self.finish().exit_code, 0)
        self.assertIn("QUITTING", self.until(Kind.ERROR).text)

    def test_flood_coalesces_updates_without_losing_candidates(self):
        self.ready("wdl_flood", info=True, options=(SHOW,))
        self.search(wdl_enabled=True)
        deadline = time.monotonic() + 5
        while self.engine.state is State.SEARCHING and time.monotonic() < deadline:
            time.sleep(.001)
        events = self.engine.poll()
        self.assertEqual([e.kind for e in events], [Kind.GO, Kind.INFO, Kind.BESTMOVE])
        self.assertEqual(self.engine.info_count, 8003)
        self.assertEqual(self.engine.oversized_stdout, 1)
        candidates = events[-1].update.snapshot.candidates
        self.assertEqual(len(candidates), 8)
        self.assertEqual(candidates[0].latest_pair.info.progress.nodes, 250)
        self.assertEqual(candidates[-1].latest_pair.info.progress.nodes, 7999)
        self.finish()

    def test_trial_wdl_requires_explicit_source_and_matching_bestmove(self):
        self.open("-u", str(FIXTURES / "experimental_wdl_engine.py"), str(self.log), "unsolicited")
        self.until(Kind.USI_OK)
        self.engine.initialize((SHOW,))
        self.until(Kind.READY)
        moves = ("K*6f", "K*6a", "G*5f", "G*5a")
        self.search(1, "go nodes 12000", moves, wdl_enabled=True)
        first = self.until(Kind.BESTMOVE).update.snapshot.candidates[0]
        self.assertIsNone(first.latest_wdl)
        self.events.clear()
        self.search(2, "go nodes 12000", moves, wdl_enabled=True,
                    experimental=ExperimentalWDLSource("a" * 64, "test"), strict_reference=True)
        second = self.until(Kind.BESTMOVE).update.snapshot.candidates[0]
        self.assertEqual(second.latest_wdl.info.wdl.kind, WDLKind.EXPERIMENTAL)
        self.finish()

    def test_unread_results_apply_backpressure_without_dropping_bestmoves(self):
        self.ready()
        accepted = []
        for number in range(1, 20):
            try:
                accepted.append(self.search(number))
            except RuntimeError as exc:
                self.assertIn("Drain pending events", str(exc))
                break
            deadline = time.monotonic() + 3
            while self.engine.state is State.SEARCHING and time.monotonic() < deadline:
                time.sleep(.001)
            self.assertEqual(self.engine.state, State.READY)
        else:
            self.fail("Expected a bounded event queue")
        events = self.engine.poll()
        self.assertLessEqual(len(events), 32)
        self.assertEqual([e.key for e in events if e.kind is Kind.BESTMOVE], accepted)
        self.search(len(accepted) + 1)
        self.assertEqual(self.until(Kind.BESTMOVE).key.search_id, len(accepted) + 1)
        self.finish()

    def test_blocked_stdin_and_flooded_stderr_do_not_block_close(self):
        script = """
import sys
import time
for line in sys.stdin:
    if line.strip() == 'usi':
        print('usiok', flush=True)
    if line.strip() == 'isready':
        print('readyok', flush=True)
    if line.strip() == 'usinewgame':
        sys.stderr.write('x' * 100000 + '\\n' + 'warning\\n' * 20000)
        sys.stderr.flush()
        time.sleep(10)
"""
        self.open("-u", "-c", script, timeouts=Timeouts(initialization_ms=3000, stop_ms=150, quit_ms=150))
        self.until(Kind.USI_OK)
        self.engine.initialize()
        self.until(Kind.READY)
        options = ("setoption name Test value " + "a" * 4000,) * 100
        self.search(options=options)
        deadline = time.monotonic() + 2
        while len(self.engine.stderr_tail()) < 16 and time.monotonic() < deadline:
            time.sleep(.001)
        self.assertEqual(self.engine.stderr_tail(), ("warning",) * 16)
        started = time.perf_counter()
        self.engine.close()
        self.assertLess(time.perf_counter() - started, .2)
        self.assertNotEqual(self.finish().exit_code, 0)
        self.assertEqual(sum(e.kind is Kind.ERROR for e in self.events), 1)

    def test_repeated_generations_reap_threads_and_processes(self):
        seen = set()
        for _ in range(8):
            self.events.clear()
            self.ready()
            self.assertNotIn(self.engine.generation, seen)
            seen.add(self.engine.generation)
            self.search()
            result = self.until(Kind.BESTMOVE)
            self.assertGreater(result.at_ns, 0)
            self.assertEqual(self.finish().exit_code, 0)
            self.assertFalse(any(t.name.startswith(f"usi-{self.engine.generation}-") for t in threading.enumerate()))

    def test_close_discards_queued_result_even_before_gui_polls(self):
        self.ready()
        key = self.search()
        with self.engine._changed:
            self.assertTrue(self.engine._changed.wait_for(lambda: self.engine.pending_result(key), timeout=5))
            self.engine.close()
            self.assertIsNone(self.engine.pending_result(key))
        self.assertEqual(self.finish().exit_code, 0)
        self.assertFalse(any(e.kind in (Kind.GO, Kind.INFO, Kind.BESTMOVE) for e in self.events))

    def test_reaping_does_not_report_finish_until_worker_has_returned(self):
        entered, release = threading.Event(), threading.Event()
        read = UsiTransport._read

        def delayed_reader(transport, stream, stderr):
            if stderr:
                entered.set()
                release.wait(5)
            read(transport, stream, stderr)

        with patch.object(UsiTransport, "_read", delayed_reader):
            self.ready()
            try:
                self.assertTrue(entered.wait(2))
                self.engine.close()
                self.assertIn("USI I/O", self.until(Kind.ERROR).text)
                self.assertIs(self.engine.state, State.REAPING)
                self.assertFalse(self.engine.reaped)
                self.assertFalse(any(e.kind is Kind.FINISHED for e in self.events))
            finally:
                release.set()
            self.assertEqual(self.finish().exit_code, 0)
            self.assertEqual(sum(e.kind is Kind.ERROR for e in self.events), 1)

    def test_close_during_launch(self):
        launch = threading.Event()
        proceed = threading.Event()
        from subprocess import Popen

        def delayed(*args, **kwargs):
            launch.set()
            self.assertTrue(proceed.wait(3))
            return Popen(*args, **kwargs)

        with patch("source.engine.usi_transport.subprocess.Popen", delayed):
            self.open("-u", str(FIXTURES / "usi_engine.py"), "normal")
            try:
                self.assertTrue(launch.wait(2))
                self.engine.close()
            finally:
                proceed.set()
            self.assertEqual(self.finish().exit_code, 0)
        self.assertEqual([e.kind for e in self.events], [Kind.STARTED, Kind.FINISHED])
