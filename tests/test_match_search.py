from functools import partial
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from threading import Event
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import QApplication

from source.controller.game_controller import AIPlayer, GameController
from source.controller.match_clock import ClockResult, MatchClock
from source.controller.match_controller import GameState, MatchController
from source.engine.ai_worker import AIWorker
from source.core.move import Move


FIRST_MOVE = Move(None, "6f", drop_piece="K")


class Player:
    def __init__(self, is_human):
        self.is_human = is_human
        self.turns = []

    def set_match_controller(self, controller):
        pass

    def start_turn(self, turn):
        self.turns.append(turn)


class MatchSearchTest(unittest.TestCase):
    def setUp(self):
        self.status = []
        self.results = []
        self.moves = []
        self.match = MatchController(
            on_status_changed=self.status.append,
            on_game_over=self.results.append,
            on_move_played=lambda side, move: self.moves.append(move),
        )
        self.black = Player(is_human=False)
        self.white = Player(is_human=True)
        self.match.setup_players(self.black, self.white)
        self.match.set_match_clock(MatchClock({"time_mode": "none"}))
        self.match.new_game()

    def test_new_match_rejects_old_move_and_error_even_on_same_position_and_side(self):
        old = self.black.turns[-1]
        move = FIRST_MOVE
        self.match.new_game()
        current = self.black.turns[-1]
        self.assertNotEqual(old.match_id, current.match_id)
        status_count = len(self.status)
        wrong_requests = (
            old,
            replace(current, match_id=old.match_id),
            replace(current, search_id=old.search_id),
            replace(current, side="white"),
        )
        for request in wrong_requests:
            self.assertFalse(self.match.submit_ai_move(request, move))
            self.assertFalse(self.match.submit_ai_error(request, "古いエラー"))
        self.assertFalse(self.match.submit_move(move))
        self.assertEqual(len(self.status), status_count)
        self.assertEqual(self.moves, [])
        self.assertEqual(self.match.position.get_move_history(), [])
        self.assertEqual(self.match.match_clock.current_side, "black")
        self.assertTrue(self.match.submit_ai_move(current, move))
        self.assertEqual(self.match.state, GameState.WAIT_HUMAN)

    def test_ai_vs_ai_accepts_only_the_current_turn(self):
        white = Player(is_human=False)
        self.match.setup_players(self.black, white)
        self.match.new_game()
        black_request = self.black.turns[-1]
        self.assertTrue(self.match.submit_ai_move(black_request, FIRST_MOVE))
        white_request = white.turns[-1]
        white_move = Move(None, "6a", drop_piece="K")
        self.assertFalse(self.match.submit_ai_move(black_request, white_move))
        self.assertTrue(self.match.submit_ai_move(white_request, white_move))
        next_black_request = self.black.turns[-1]
        self.assertEqual(next_black_request.side, "black")
        self.assertNotEqual(next_black_request.search_id, black_request.search_id)
        self.assertTrue(self.match.is_current_search(next_black_request))

    def test_undo_restarts_same_position_with_fresh_search(self):
        first = self.black.turns[-1]
        move = FIRST_MOVE
        self.assertEqual(self.match.undo_moves(1), 0)
        self.assertTrue(self.match.is_current_search(first))
        self.assertTrue(self.match.submit_ai_move(first, move))
        self.assertEqual(self.match.undo_moves(1), 1)
        second = self.black.turns[-1]
        self.assertEqual(first.match_id, second.match_id)
        self.assertNotEqual(first.search_id, second.search_id)
        self.assertFalse(self.match.submit_ai_error(first, "古いエラー"))
        self.assertFalse(self.match.submit_ai_move(first, move))
        self.assertTrue(self.match.submit_ai_move(second, move))
        self.assertFalse(self.match.submit_ai_move(second, move))

    def test_timeout_rejects_late_notifications(self):
        request = self.black.turns[-1]
        move = FIRST_MOVE
        self.match.match_clock.is_current_turn_timeout = Mock(return_value=True)
        self.assertTrue(self.match.check_timeout())
        self.assertFalse(self.match.submit_ai_move(request, move))
        self.assertFalse(self.match.submit_ai_error(request, "古いエラー"))
        self.assertFalse(self.match.check_timeout())
        self.assertEqual(self.results, ["white"])
        self.assertEqual(self.match.state, GameState.ENDED)
        self.assertIsNone(self.match.match_clock.current_side)
        self.assertEqual(self.moves, [])

    def test_timeout_during_move_validation_rolls_back_tentative_move(self):
        request = self.black.turns[-1]
        self.match.match_clock.finish_turn = Mock(return_value=ClockResult(True, 1))
        self.assertFalse(self.match.submit_ai_move(request, FIRST_MOVE))
        self.assertEqual(self.match.position.get_move_history(), [])
        self.assertEqual(self.match.current_side(), "black")
        self.assertEqual(self.moves, [])
        self.assertEqual(self.results, ["white"])
        self.assertTrue(self.match.is_ended())

    def test_current_ai_error_ends_match_once(self):
        request = self.black.turns[-1]
        self.assertTrue(self.match.submit_ai_error(request, "起動失敗"))
        self.assertFalse(self.match.submit_ai_error(request, "重複エラー"))
        self.assertIn("起動失敗", self.status[-1])
        self.assertIsNone(self.match.match_clock.current_side)
        self.assertEqual(self.results, [None])
        self.assertTrue(self.match.is_ended())

    def test_illegal_ai_move_ends_match(self):
        request = self.black.turns[-1]
        self.assertFalse(self.match.submit_ai_move(request, Move(None, "9i", drop_piece="P")))
        self.assertIn("不正な手", self.status[-1])
        self.assertTrue(self.match.is_ended())

    def test_normal_game_over_blocks_further_moves(self):
        request = self.black.turns[-1]
        move = FIRST_MOVE
        with patch.object(self.match.position, "is_checkmate", return_value=True), \
             patch.object(self.match.position, "get_game_result", return_value="black"):
            self.assertTrue(self.match.submit_ai_move(request, move))
        self.assertTrue(self.match.is_ended())
        self.assertFalse(self.match.submit_ai_error(request, "古いエラー"))
        self.assertFalse(self.match.submit_move(Move(None, "6a", drop_piece="K")))
        self.assertEqual(self.results, ["black"])

    def test_undo_without_history_keeps_human_clock_running(self):
        self.match.setup_players(Player(is_human=True), self.white)
        self.match.new_game()
        started_at = self.match.match_clock.turn_started_at
        self.assertEqual(self.match.undo_moves(1), 0)
        self.assertEqual(self.match.match_clock.turn_started_at, started_at)
        self.assertEqual(self.match.state, GameState.WAIT_HUMAN)


class QtSearchDeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def wait_until(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.001)
        self.app.processEvents()
        self.assertTrue(predicate())

    def test_delayed_qthread_result_after_switch_is_ignored(self):
        for fail in (False, True):
            with self.subTest(old_worker_fails=fail):
                self.check_delayed_notification(fail)

    def check_delayed_notification(self, fail):
        logs = []
        status = []
        callback_threads = []

        def record_status(message):
            status.append(message)
            callback_threads.append(QThread.currentThread())

        board = Mock(spec=[])
        controller = GameController(board, status_callback=record_status, debug_log_callback=logs.append)
        settings = {"black_player": "AI", "white_player": "Human", "black_engine_path": sys._base_executable}
        fixture = Path(__file__).parent / "fixtures" / "usi_engine.py"
        with TemporaryDirectory() as directory:
            release = Path(directory) / "release"
            arguments = ("-u", str(fixture), "gated_exit" if fail else "gated_move", str(release))
            with patch("source.controller.game_controller.AIWorker", partial(AIWorker, arguments=arguments)):
                controller.new_game_from_settings(settings)
                old = controller.black_player
                self.assertIsInstance(old, AIPlayer)
                queued = Event()
                notification = old._worker.error if fail else old._worker.move_ready
                notification.connect(lambda *_: queued.set(), Qt.ConnectionType.DirectConnection)
                try:
                    self.wait_until(lambda: any("< info string searching" in line for line in logs))
                    # Queue the real notification while the GUI thread is still on the old match.
                    release.touch()
                    self.assertTrue(queued.wait(2))
                    controller.new_game_from_settings({"black_player": "Human", "white_player": "Human"})
                    self.assertIn(old, controller._engines.values())
                    self.assertEqual(controller.match_controller.state, GameState.ENDED)
                    self.wait_until(lambda: controller.match_controller.state == GameState.WAIT_HUMAN)
                finally:
                    release.touch()
                    self.wait_until(lambda: not controller.drain_ai_turns())
        self.assertFalse(any("AIエラー" in message for message in status))
        self.assertEqual(controller.position.get_move_history(), [])
        self.assertFalse(old.is_busy)
        self.assertTrue(all(thread == self.app.thread() for thread in callback_threads))
        if not fail:
            self.assertIn("[black] > go depth 1", logs)


if __name__ == "__main__":
    unittest.main()
