from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import enumerate as threads
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, wait_for_qt
from source.controller.end_settings import Adjudication
from source.controller.match_controller import EndReason, GameState
from source.core.move import Move
from source.debug_log import DebugLogLimits, LogKind, LogLoss, LogSeat, TurnLogState
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.engine.usi_parser import ResponseKind
from source.engine.usi_process import STDERR_LINE_LIMIT, STDOUT_LINE_LIMIT, USIProcess
from source.gui.debug_window import DebugWindow
from source.gui.kifu_dialogs import SaveChoice
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat
from test_ai_move_pacing import ManualTimer
from test_engine_communication import FIXTURE, PYTHON
from test_impasse import contested_position
from test_match_search import FIRST_MOVE


FLOOD_ENGINE = r"""
import sys

for line in sys.stdin:
    command = line.strip()
    if command == 'usi':
        sys.stdout.write('x' * (256 * 1024 + 1) + '\nusiok\n')
        sys.stdout.flush()
    elif command == 'isready':
        print('readyok', flush=True)
    elif command.startswith('go '):
        sys.stderr.write('e' * (64 * 1024 + 1) + '\nnormal stderr\n')
        sys.stderr.flush()
        sys.stdout.write('info depth 3\n' * 2500)
        sys.stdout.write('bestmove K*1f ' + 'x' * (256 * 1024) + '\n')
        sys.stdout.write('info depth 4\nbestmove K*6f\n')
        sys.stdout.flush()
    elif command == 'quit':
        break
"""


class DebugLogIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        prefs = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=prefs)
        self.debug = self.window.debug_window
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.actions = self.window.file_actions
        self.modes = {}
        self.players = []
        self.legacy = []
        self.info_signals = []
        self.received_info = Counter()
        factory = patch("source.controller.game_controller.AIWorker", self.worker)
        factory.start()
        self.addCleanup(factory.stop)
        self.addCleanup(self.close)
        self.window.show()

    def worker(self, side, **kwargs):
        self.players.append(self.game.black_player if side == "black" else self.game.white_player)
        mode = self.modes[side]
        arguments = ("-u", "-c", FLOOD_ENGINE) if mode == "flood" else ("-u", str(FIXTURE), mode)
        worker = AIWorker(side, **kwargs, arguments=arguments,
                          timeouts=EngineTimeouts(stop_ms=250, quit_ms=250))
        worker.debug_log.connect(self.legacy.append, Qt.ConnectionType.DirectConnection)

        worker.info.connect(lambda _request, info: self.info_signals.append(info),
                            Qt.ConnectionType.DirectConnection)
        handle_response = worker._handle_response

        def observe(response):
            if response.kind is ResponseKind.INFO:
                self.received_info[response.text] += 1
            handle_response(response)

        worker._handle_response = observe
        return worker

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=7), "Qt処理の完了待ちが時間切れ")

    def close(self):
        with patch.object(self.actions.dialogs, "choose_exit", return_value="wait"):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.game._engines and not self.actions.saves.busy)
        self.addCleanup(destroy_widgets, self.window, self.debug)
        self.assertFalse(self.debug._drain_timer.isActive())
        self.assertFalse(self.debug.inbox.enabled)
        self.assertEqual(self.debug.inbox.stats()[0], 0)
        for player in self.players:
            self.assertIsNone(player._thread)
            self.assertIsNone(player._worker)
        self.assertFalse(self.actions.worker.busy or self.window._replay_preparation.busy)
        self.wait(lambda: not any(t.name.startswith(("ki2-save", "ki2-replay")) for t in threads()))
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def start(self, black=None, white=None, *, position=None, **settings):
        self.modes = {"black": black, "white": white}
        settings = {"black_player": "AI" if black else "Human", "white_player": "AI" if white else "Human",
                    "black_engine_path": PYTHON, "white_engine_path": PYTHON, **settings}
        if position is None:
            self.game.new_game_from_settings(settings)
        else:
            self.game._request_new_game(settings, position)

    def entries(self):
        return tuple(self.debug.journal.entries())

    def use_manual_timer(self):
        self.now = 0.0
        self.manual = ManualTimer()
        self.match._now = lambda: self.now
        self.match._schedule_ai_move = self.manual.arm

    def reflect(self):
        self.now = self.match._pending_ai_move.due_at
        self.manual.active()

    def test_usi_framing_has_independent_bounds_for_split_and_invalid_lines(self):
        process = USIProcess()
        process._encoding = "utf-8"
        out, err, oversized = [], [], []
        process.stdout_line.connect(out.append)
        process.stderr_line.connect(err.append)
        process.oversized_line.connect(lambda *args: oversized.append(args))
        for channel, limit, good in (("stdout", STDOUT_LINE_LIMIT, b"readyok"),
                                     ("stderr", STDERR_LINE_LIMIT, b"next")):
            buffer = getattr(process, "_" + channel)
            signal = getattr(process, channel + "_line")
            process._receive(b"x" * limit, buffer, signal)
            self.assertEqual(len(buffer), limit)
            process._receive(b"y" * (4 * limit), buffer, signal)
            self.assertFalse(buffer)
            process._receive(good + b"\n" + good[:2], buffer, signal)
            process._receive(good[2:] + b"\r\n\xf0\n", buffer, signal)
        self.assertEqual(out, ["readyok", "\ufffd"])
        self.assertEqual(err, ["next", "\ufffd"])
        self.assertEqual(oversized, [("stdout", STDOUT_LINE_LIMIT), ("stderr", STDERR_LINE_LIMIT)])

    def test_flood_does_not_block_control_or_info_even_with_recording_off(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.debug.clear()
                self.info_signals.clear()
                self.received_info.clear()
                self.debug.set_recording(enabled)
                self.assertEqual(self.debug._drain_timer.isActive(), enabled)
                if enabled:
                    # Even if Windows fragments the USI write, nothing drains this queue until the move lands.
                    self.debug._drain_timer.stop()
                self.start("flood")
                self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
                self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
                result = self.game.search_info_snapshot().black.previous
                self.assertEqual(self.received_info["depth 3"], 2500)
                self.assertEqual(self.received_info["depth 4"], 1)
                self.assertEqual(result.update.snapshot.progress.depth, 4)
                self.assertEqual(self.info_signals, [])
                self.assertFalse(self.legacy)
                if enabled:
                    self.debug._drain_timer.start()
                    self.wait(lambda: any(row.kind is LogKind.COMMITTED for row in self.entries()))
                    self.assertEqual(sum(row.kind is LogKind.OVERSIZED for row in self.entries()), 3)
                    self.assertTrue(any(row.text == "readyok" for row in self.entries()))
                    self.assertEqual([row.text for row in self.entries() if row.kind is LogKind.BESTMOVE],
                                     ["bestmove K*6f"])
                    counts = self.debug.inbox.stats()[2]
                    self.assertGreater(counts[LogLoss.WAITING, LogSeat.BLACK, LogKind.INFO], 0)
                    self.assertEqual(counts[LogLoss.OVERSIZED, LogSeat.BLACK, LogKind.OVERSIZED], 3)
                else:
                    self.assertFalse(self.entries() or self.debug.inbox.stats()[0])
                self.game.interrupt_match()
                self.wait(lambda: not self.game._engines)

    def test_hidden_window_retains_model_without_document_and_reopens(self):
        self.assertFalse(self.debug.isVisible())
        self.debug.mode_combo.setCurrentIndex(self.debug.mode_combo.findData("chronological"))
        self.debug.append_log("<b>通信をプレーンテキストで表示</b>")
        self.wait(lambda: any(row.text.startswith("<b>") for row in self.entries()))
        self.assertFalse(self.debug.log_edit.toPlainText())
        self.debug.show()
        self.assertIn("<b>通信をプレーンテキストで表示</b>", self.debug.log_edit.toPlainText())
        self.debug.close()
        self.assertFalse(self.debug.log_edit.toPlainText())
        self.debug.show()
        self.assertIn("<b>", self.debug.log_edit.toPlainText())
        self.debug.clear_button.click()
        self.assertFalse(self.debug.log_edit.toPlainText() or self.entries())

    def test_visible_log_marks_queue_drops_and_bounds_document(self):
        limits = DebugLogLimits(waiting_rows=50, retained_rows=40)
        window = DebugWindow(limits)
        window.mode_combo.setCurrentIndex(window.mode_combo.findData("chronological"))
        self.addCleanup(destroy_widgets, window)
        self.addCleanup(window.close)
        self.addCleanup(window.shutdown)
        window.show()
        for _ in range(500):
            window.append_log("x" * 800)
        self.wait(lambda: "取り込み待ち超過" in window.log_status.text())
        window.append_log("別の行")
        self.wait(lambda: "保持上限による削除" in window.log_status.text())
        self.assertLessEqual(window.log_edit.document().blockCount(), 40)

    def test_phase_boundary_uses_search_snapshot_even_when_gui_has_already_moved(self):
        self.use_manual_timer()
        self.start("repetition", "repetition", ai_move_min_ms=500)
        for _ in range(13):
            self.wait(lambda: self.manual.active is not None)
            self.reflect()
        self.wait(lambda: any(row.kind is LogKind.COMMITTED and row.context.target_ply == 13
                              for row in self.entries()))
        commits = {row.context.target_ply: row for row in self.entries() if row.kind is LogKind.COMMITTED}
        placement = commits[12].context
        battle = commits[13].context
        self.assertEqual((placement.phase, placement.seat, placement.seat_ply,
                          placement.phase_ply, placement.confirmed_plies),
                         ("配置", LogSeat.WHITE, 6, 12, 11))
        self.assertEqual((battle.phase, battle.seat, battle.seat_ply, battle.phase_ply, battle.confirmed_plies),
                         ("対局", LogSeat.BLACK, 1, 1, 12))
        self.assertEqual(placement.match_id, battle.match_id)
        self.assertNotEqual(placement.engine.generation, battle.engine.generation)
        self.assertTrue(battle.engine.name.startswith("test-engine-"))

    def test_live_undo_and_new_match_separate_old_searches_and_engine_generations(self):
        self.start(white="normal")
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        for _ in range(2):
            self.assertTrue(self.game.submit_human_move(FIRST_MOVE))
            self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
            if not self.match.undo_generation:
                self.game.undo_move()
        self.wait(lambda: sum(row.kind is LogKind.COMMITTED for row in self.entries()) >= 2)
        old, current = [row.context for row in self.entries() if row.kind is LogKind.COMMITTED]
        self.assertEqual(old.target_ply, current.target_ply)
        self.assertGreater(current.turn_id, old.turn_id)
        self.assertGreater(current.revision, old.revision)
        self.assertGreater(current.undo_generation, old.undo_generation)
        self.assertNotEqual(old.search_key, current.search_key)
        self.assertEqual(old.engine.generation, current.engine.generation)
        human_key = replace(current.turn_key, seat=LogSeat.BLACK)
        self.assertEqual(self.debug.journal.turn_logs(human_key)[0], TurnLogState.HUMAN)
        self.start("normal")
        self.wait(lambda: any(row.kind is LogKind.COMMITTED and row.context.match_id != current.match_id
                              for row in self.entries()))
        new = [row.context for row in self.entries() if row.kind is LogKind.COMMITTED][-1]
        self.assertGreater(new.series_id, current.series_id)
        self.assertGreater(new.engine.generation, current.engine.generation)
        self.assertEqual(new.seat, LogSeat.BLACK)

    def test_autoswap_rebinds_engine_and_cancellation_does_not_publish_old_move(self):
        self.use_manual_timer()
        self.start("impasse_black", position=contested_position(), ai_move_min_ms=500,
                   mutual_entry_enabled=True, mutual_entry_plies=1,
                   mutual_entry_adjudication=Adjudication.SWAP, automatic_restart=True)
        self.wait(lambda: self.manual.active is not None)
        stale, old = self.manual.active, self.match._pending_ai_move
        old_player = self.game.black_player
        self.modes["white"] = "normal"
        self.reflect()
        self.wait(lambda: self.match.match_id != old.request.match_id and self.match.state is GameState.WAIT_HUMAN)
        self.assertTrue(self.game.submit_human_move(FIRST_MOVE))
        self.wait(lambda: self.manual.active is not None)
        pending = self.match._pending_ai_move
        stale()
        old_player._on_move_ready(old.request, old.move)
        self.assertIs(self.match._pending_ai_move, pending)
        self.game.interrupt_match()
        self.wait(lambda: not self.game._engines)
        self.wait(lambda: any(row.kind is LogKind.CANCELLED for row in self.entries()))
        before, = [row.context for row in self.entries() if row.kind is LogKind.COMMITTED]
        after, = [row.context for row in self.entries() if row.kind is LogKind.CANCELLED]
        self.assertEqual(before.series_id, after.series_id)
        self.assertEqual((before.seat, after.seat), (LogSeat.BLACK, LogSeat.WHITE))
        self.assertGreater(after.engine.generation, before.engine.generation)
        self.assertNotEqual(after.match_id, before.match_id)
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])

    def test_wait_and_interrupt_keeps_clock_and_only_committed_moves_in_kifu(self):
        self.use_manual_timer()
        self.start("impasse_black", "impasse_white", position=contested_position(), ai_move_min_ms=1000,
                   time_mode="main_time", main_time_min=1,
                   autosave=AutosaveSettings(True, self.root, interrupted=True))
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
        clock = self.game.match_clock
        self.now = 0.75
        self.assertEqual(clock.elapsed_ms(), 0)
        self.reflect()
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
        self.assertEqual(clock.snapshot_remaining(), {"black": 60_000, "white": 60_000})
        path = self.root / "manual.ki2"
        with patch.object(self.actions.dialogs, "choose_save", return_value=SaveChoice(str(path), Ki2OutputFormat.ENRICHED)):
            self.window.save_kifu_action.trigger()
        self.wait(lambda: path.exists() and not self.actions.worker.busy)
        stale = self.manual.active
        self.game.interrupt_match()
        self.wait(lambda: not self.game._engines and not self.actions.saves.busy)
        stale()
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
        moves = (Move("6b", "5b"),)
        outputs = list(self.root.glob("*.ki2"))
        self.assertEqual(len(outputs), 2)
        self.assertTrue(all(load_ki2(path).record.moves == moves for path in outputs))
        self.wait(lambda: any(row.kind is LogKind.CANCELLED for row in self.entries()))
        self.assertEqual(sum(row.kind is LogKind.COMMITTED for row in self.entries()), 1)

    def test_engine_error_during_wait_is_linked_to_the_cancelled_search(self):
        self.use_manual_timer()
        self.start("normal", ai_move_min_ms=500)
        self.wait(lambda: self.match.state is GameState.WAIT_AI_MOVE)
        stale = self.manual.active
        self.game._on_engine_failure(self.game.black_player, None, "diagnostic engine exit")
        self.wait(lambda: not self.game._engines)
        self.wait(lambda: any(row.kind is LogKind.ERROR for row in self.entries()))
        stale()
        self.assertIs(self.match.result.reason, EndReason.ENGINE_ERROR)
        records = [row for row in self.entries() if row.kind in (LogKind.ACCEPTED, LogKind.WAITING,
                                                                LogKind.CANCELLED, LogKind.ERROR)]
        self.assertEqual([row.kind for row in records], [LogKind.ACCEPTED, LogKind.WAITING,
                                                        LogKind.CANCELLED, LogKind.ERROR])
        self.assertEqual(len({row.context.search_key for row in records}), 1)
        self.assertFalse(self.match.position.move_history)
