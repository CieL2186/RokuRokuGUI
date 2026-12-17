from pathlib import Path
from tempfile import TemporaryDirectory
from threading import enumerate as threads
from time import monotonic, perf_counter
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, wait_for_qt
from source.controller.end_settings import Adjudication
from source.controller.game_controller import AIPlayer
from source.controller.match_controller import EndReason, GameState
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.engine.search_limits import SearchMode, SearchSettings
from source.gui.kifu_dialogs import SaveChoice
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat
from test_ai_move_pacing import ManualTimer
from test_engine_communication import FIXTURE, PYTHON
from test_impasse import contested_position
from test_match_search import FIRST_MOVE


class AiMovePacingGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.preferences = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=self.preferences)
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.actions = self.window.file_actions
        self.logs = []
        self.game._debug_log_callback = self.logs.append
        self.window.show()
        self.modes = {}
        self.players = []
        factory = patch("source.controller.game_controller.AIWorker", self.worker)
        factory.start()
        self.addCleanup(factory.stop)
        self.addCleanup(self.close)

    def worker(self, side, **kwargs):
        self.players.append(self.game.black_player if side == "black" else self.game.white_player)
        return AIWorker(side, **kwargs, arguments=("-u", str(FIXTURE), self.modes[side]),
                        timeouts=EngineTimeouts(stop_ms=250, quit_ms=250))

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=6), "Qt処理の完了待ちが時間切れ")

    def close(self):
        with patch.object(self.actions.dialogs, "choose_exit", return_value="cancel"):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.game._engines and not self.actions.saves.busy)
        self.addCleanup(destroy_widgets, self.window, self.window.debug_window)
        timer = self.game._ai_move_timer
        if timer is not None:
            self.assertFalse(timer.isActive())
        for player in self.players:
            self.assertIsNone(player._thread)
            self.assertIsNone(player._worker)
        self.assertFalse(self.actions.worker.busy or self.window._replay_preparation.busy)
        self.wait(lambda: not any(t.name.startswith(("ki2-save", "ki2-replay")) for t in threads()))
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def start(self, black="normal", white=None, *, position=None, minimum=1000, **settings):
        self.modes = {"black": black, "white": white}
        settings = {"black_player": "AI" if black else "Human", "white_player": "AI" if white else "Human",
                    "black_engine_path": PYTHON, "white_engine_path": PYTHON, **settings}
        if minimum is not None:
            settings["ai_move_min_ms"] = minimum
        if position is None:
            self.game.new_game_from_settings(settings)
        else:
            self.game._request_new_game(settings, position)

    def use_manual_timer(self):
        self.now = monotonic()
        self.manual = ManualTimer()
        self.match._now = lambda: self.now
        self.match._schedule_ai_move = self.manual.arm

    def reflect(self):
        self.now = self.match._pending_ai_move.due_at
        self.manual.active()

    def test_qt_timer_applies_two_ai_turns_and_gui_remains_responsive(self):
        due, reflected, pulse = [], [], []
        original_turn = AIPlayer.start_turn
        original_commit = self.match.on_move_played

        def start_turn(player, request):
            due.append(self.match._ai_move_due_at)
            original_turn(player, request)

        def commit(side, move):
            reflected.append(perf_counter())
            original_commit(side, move)

        heartbeat = QTimer(self.window)
        heartbeat.timeout.connect(lambda: pulse.append(self.match.state))
        heartbeat.start(15)
        self.addCleanup(heartbeat.stop)
        self.match.on_move_played = commit
        with patch.object(AIPlayer, "start_turn", start_turn):
            self.start(white="normal", minimum=500)
            self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
            timer = self.game._ai_move_timer
            self.assertTrue(timer.isSingleShot() and timer.isActive())
            self.assertEqual(timer.timerType(), Qt.TimerType.PreciseTimer)
            self.window.flip_board_action.trigger()
            self.window.resize(self.window.width() + 100, self.window.height() + 30)
            self.assertTrue(self.window.flip_board_action.isChecked())
            self.wait(lambda: len(reflected) == 2)
        self.assertEqual([m.to_usi() for m in self.match.position.move_history], ["K*6f", "K*6a"])
        self.assertTrue(all(when >= earliest for when, earliest in zip(reflected, due)))
        self.assertGreater(pulse.count(GameState.WAIT_AI_MOVE), 1)
        self.wait(lambda: self.match.state == GameState.WAIT_AI_MOVE)
        self.assertTrue(timer.isActive())
        self.game.interrupt_match()
        self.assertFalse(timer.isActive())
        self.wait(lambda: not self.game._engines)
        self.assertEqual(len(reflected), 2)

    def test_fixed_and_clock_go_and_worker_response_deadline_unchanged(self):
        self.use_manual_timer()
        cases = ((SearchSettings(SearchMode.DEPTH, 4, 60000), "go depth 4"),
                 (SearchSettings(SearchMode.NODES, 120, 120000), "go nodes 120"),
                 (SearchSettings(SearchMode.MOVETIME, 1500), "go movetime 1500"),
                 (SearchSettings(SearchMode.CLOCK), "go btime 0 wtime 0 byoyomi 5000"))
        original = AIWorker.search
        commands = []

        def search(worker, request):
            commands.append(request)
            original(worker, request)

        with patch.object(AIWorker, "search", search):
            for settings, expected in cases:
                with self.subTest(settings=settings):
                    baseline, paced = len(commands), len(commands) + 1
                    for minimum in (0, 1000):
                        self.start(minimum=minimum, time_mode="byoyomi", black_byoyomi_ms=5000,
                                   black_search_settings=settings)
                        target = GameState.WAIT_HUMAN if minimum == 0 else GameState.WAIT_AI_MOVE
                        self.wait(lambda: self.match.state == target)
                        self.game.interrupt_match()
                        self.wait(lambda: not self.game._engines)
                    self.assertEqual(len(commands), paced + 1)
                    self.assertEqual(commands[baseline].go_command, expected)
                    self.assertEqual(commands[paced].go_command, expected)
                    self.assertEqual(commands[baseline].position_command, commands[paced].position_command)
                    self.assertEqual(commands[baseline].response_timeout_ms, commands[paced].response_timeout_ms)

    def test_zero_runs_full_mock_game_without_creating_timer(self):
        self.start("repetition", "repetition", minimum=None)
        self.wait(self.match.is_ended)
        self.wait(lambda: not self.game._engines)
        self.assertIs(self.match.result.reason, EndReason.REPETITION)
        self.assertEqual(len(self.match.position.move_history), 28)
        self.assertIsNone(self.game._ai_move_timer)
        self.assertEqual(self.logs.count("[black] > usinewgame"), 1)
        self.assertEqual(self.logs.count("[white] > usinewgame"), 1)

    def test_pending_battle_move_excluded_from_manual_and_exit_autosave(self):
        self.use_manual_timer()
        products = []
        self.actions.saves.auto_saved.connect(lambda event, result: products.append((event, result)))
        self.start("impasse_black", "impasse_white", position=contested_position(),
                   autosave=AutosaveSettings(True, self.root, interrupted=True))
        self.wait(lambda: self.manual.active is not None)
        self.reflect()
        self.wait(lambda: self.manual.active is not None)
        notify = self.manual.active
        # Only the first move is present while the second is held by the timer.
        self.assertEqual(self.match.position.move_history, [Move("6b", "5b")])
        self.assertEqual(self.match.position.get_piece_at("1e"), "k")
        self.assertEqual(len(self.match.repetition_history), 2)
        self.assertFalse(self.window.resign_action.isEnabled())
        self.window.undo_button.click()
        self.game.handle_square_clicked("1e")
        self.game.select_hand_piece("white", "P")
        self.assertIs(self.manual.active, notify)
        self.assertTrue(self.window.save_kifu_action.isEnabled())
        path = self.root / "manual.ki2"
        choice = SaveChoice(str(path), Ki2OutputFormat.ENRICHED)
        with patch.object(self.actions.dialogs, "choose_save", return_value=choice):
            self.window.save_kifu_action.trigger()
        self.wait(lambda: path.exists() and not self.actions.worker.busy)
        manual = load_ki2(path)
        self.assertEqual(manual.record.moves, (Move("6b", "5b"),))
        with patch.object(self.actions.dialogs, "choose_exit", return_value="back") as back:
            self.assertFalse(self.window.close())
        back.assert_called_once()
        self.assertTrue(self.window.isVisible())
        self.assertIs(self.manual.active, notify)

        with patch.object(self.actions.dialogs, "choose_exit", return_value="wait") as confirm:
            self.window.close()
            self.wait(lambda: not self.window.isVisible())
        confirm.assert_called_once()
        self.assertIsNone(self.manual.active)
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
        self.assertEqual(len(products), 1)
        event, result = products[0]
        saved = load_ki2(result.destination)
        self.assertEqual(saved.record, event.captured.record)
        self.assertEqual(saved.record.moves, manual.record.moves)
        self.assertEqual(saved.facts.final_position_key, manual.facts.final_position_key)
        notify()
        self.assertEqual(len(self.match.position.move_history), 1)

    def test_new_match_discards_old_timer_and_worker_notifications(self):
        self.use_manual_timer()
        self.start()
        self.wait(lambda: self.manual.active is not None)
        old_player = self.game.black_player
        old = self.match._pending_ai_move
        old_notify = self.manual.active
        for invalid in (True, "1000", 1.0, 1, -500, 3500):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.game.new_game_from_settings({"ai_move_min_ms": invalid})
                self.assertIs(self.manual.active, old_notify)
                self.assertIs(self.match._pending_ai_move, old)
        self.start(minimum=500)
        self.wait(lambda: self.manual.active is not None and self.manual.active is not old_notify)
        self.assertIsNone(old_player._worker)
        self.assertIsNone(old_player._thread)
        self.assertNotEqual(self.match.match_id, old.request.match_id)
        self.game._on_engine_failure(old_player, None, "late old worker failure")
        old_player._on_move_ready(old.request, old.move)
        old_notify()
        self.assertIs(self.match.state, GameState.WAIT_AI_MOVE)
        self.assertFalse(self.match.position.move_history)
        self.reflect()
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])

    def test_match_settings_dialog_can_be_cancelled_while_move_reflects(self):
        self.use_manual_timer()
        self.start()
        self.wait(lambda: self.manual.active is not None)
        old_match_id = self.match.match_id

        def cancel_dialog():
            self.assertTrue(self.window._match_dialog_active)
            self.assertIs(self.match.state, GameState.WAIT_AI_MOVE)
            self.reflect()
            return 0

        with patch.object(self.window.match_setting_dialog, "exec", side_effect=cancel_dialog):
            self.window.match_action.trigger()
        self.assertEqual(self.match.match_id, old_match_id)
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
        self.assertIs(self.match.state, GameState.WAIT_HUMAN)

    def test_current_engine_exit_after_bestmove_discards_pending_move(self):
        self.use_manual_timer()
        self.start("move_then_exit")
        self.wait(self.match.is_ended)
        self.wait(lambda: not self.game._engines)
        self.assertTrue(self.manual.calls, "bestmove が異常終了前に保留されたこと")
        self.assertIsNone(self.manual.active)
        self.assertIs(self.match.result.reason, EndReason.ENGINE_ERROR)
        self.assertFalse(self.match.position.move_history)
        self.manual.calls[-1][1]()
        self.assertFalse(self.match.position.move_history)

    def test_rematch_confirmation_and_automatic_swap_inherit_pacing(self):
        self.use_manual_timer()
        for method, automatic in ((Adjudication.RESTART, False), (Adjudication.SWAP, True)):
            with self.subTest(method=method, automatic=automatic):
                self.start("impasse_black", position=contested_position(), minimum=2000,
                           mutual_entry_enabled=True, mutual_entry_plies=1, mutual_entry_adjudication=method,
                           automatic_restart=automatic)
                self.wait(lambda: self.manual.active is not None)
                stale = self.manual.active
                before = self.match.match_id
                self.modes = {"black": "normal", "white": "normal"}
                with patch.object(self.game, "_confirm_rematch", return_value=True) as confirm:
                    self.reflect()
                    self.wait(lambda: self.match.match_id != before and self.match.state != GameState.PREPARING)
                if automatic:
                    confirm.assert_not_called()
                    self.assertTrue(self.game.submit_human_move(FIRST_MOVE))
                else:
                    confirm.assert_called_once()
                self.wait(lambda: self.manual.active is not None)
                self.assertEqual(self.manual.calls[-1][0], 2000)
                stale()
                self.assertIs(self.match.state, GameState.WAIT_AI_MOVE)
                self.assertEqual(len(self.match.position.move_history), int(automatic))
                self.assertEqual(self.game.finished_matches[0].moves, (Move("6b", "5b"),))
                self.game.interrupt_match()
                self.wait(lambda: not self.game._engines)
