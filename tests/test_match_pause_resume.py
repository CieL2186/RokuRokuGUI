from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from source.controller.game_controller import GameController
from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason, GameState, MatchController
from source.core.move import Move
from source.core.position import Position
from source.kifu.autosave import AutosaveSettings
from test_ai_move_pacing import ManualTimer
from test_match_search import FIRST_MOVE, Player
from test_repetition import position_for


class MatchPauseResumeTest(unittest.TestCase):
    def start(self, *, mode="byoyomi", lose=True, ai=False, minimum=0, position=None):
        self.now = 0.0
        self.timer = ManualTimer()
        self.ended = Mock()
        self.moves = Mock()
        self.match = MatchController(now=lambda: self.now, schedule_ai_move=self.timer.arm,
                                     on_end_committed=self.ended, on_move_played=self.moves)
        self.black, self.white = Player(not ai), Player(not ai)
        self.match.setup_players(self.black, self.white)
        self.clock = MatchClock({"time_mode": mode, "lose_on_time": lose, "byoyomi_ms": 500,
                                 "increment_ms": 200}, now=lambda: self.now)
        self.clock.remaining_ms.update(black=300 if mode == "increment" else 500, white=3000)
        self.match.set_match_clock(self.clock)
        self.match.new_game(position, ai_move_min_ms=minimum)

    def identity(self):
        match = self.match
        return (match.match_id, match.turn_id, match.revision, match.undo_generation,
                match.position.repetition_key(), tuple(match.position.move_history))

    def test_human_turn_clock_and_history_survive_repeated_pauses_in_each_mode(self):
        for mode in ("main_time", "byoyomi", "increment", "none"):
            with self.subTest(mode=mode):
                self.start(mode=mode)
                before = self.identity()
                committed = self.clock.snapshot_remaining()
                old_turn = self.match.human_turn()
                for count in (1, 2, 3):
                    self.now += .125
                    self.assertTrue(self.match.pause())
                    self.assertIs(self.match.state, GameState.PAUSED)
                    self.assertFalse(self.match.pause())
                    self.assertFalse(self.match.submit_move(FIRST_MOVE))
                    self.assertFalse(self.match.submit_human_resignation(old_turn))
                    self.assertFalse(self.match.undo_move())
                    self.now += 16
                    self.assertFalse(self.match.check_timeout())
                    self.assertEqual(self.clock.elapsed_ms(), count * 125)
                    self.assertEqual(self.clock.visible_remaining_ms("black"),
                                     None if mode == "none" else 500 - count * 125)
                    self.assertEqual(self.clock.snapshot_remaining(), committed)
                    self.assertTrue(self.match.resume())
                    self.assertFalse(self.match.resume())
                    self.assertFalse(self.match.submit_human_resignation(old_turn))
                    self.assertEqual(self.identity(), before)
                self.ended.assert_not_called()
                self.assertTrue(self.match.submit_move(FIRST_MOVE))
                self.moves.assert_called_once_with("black", FIRST_MOVE)
                self.assertEqual(self.match._clock_history, [committed])
                expected = 125 if mode in ("main_time", "increment") else committed["black"]
                self.assertEqual(self.clock.remaining_ms["black"], expected)

    def test_pause_arbitrates_the_clock_using_one_sample(self):
        for millis, lose, paused in ((499, True, True), (500, True, True), (501, True, False),
                                      (900, False, True)):
            with self.subTest(millis=millis, lose=lose):
                self.start(lose=lose)
                clock_now = Mock(side_effect=[millis / 1000])
                self.clock._turn_now = clock_now
                self.assertEqual(self.match.pause(), paused)
                clock_now.assert_called_once_with()
                if paused:
                    self.assertEqual(self.clock.elapsed_ms(), millis)
                    self.assertEqual(self.clock.visible_remaining_ms("black"), max(0, 500 - millis))
                    self.ended.assert_not_called()
                else:
                    self.ended.assert_called_once()
                    self.assertIs(self.match.result.reason, EndReason.TIMEOUT)
                    self.assertIsNone(self.clock.current_side)

    def test_submillisecond_segments_accumulate_before_rounding(self):
        self.start(mode="increment")
        for _ in range(20):
            self.now += .0004
            self.assertTrue(self.match.pause())
            self.now += 10
            self.assertTrue(self.match.resume())
        self.assertEqual(self.clock.elapsed_ms(), 8)
        self.assertTrue(self.match.submit_move(FIRST_MOVE))
        self.assertEqual(self.clock.remaining_ms["black"], 492)

    def test_ai_pace_and_timeout_use_the_same_pause_sample(self):
        self.start(ai=True, minimum=1000)
        now = Mock(side_effect=[.500])
        self.match._now = now
        self.clock._turn_now = now
        self.assertTrue(self.match.pause())
        now.assert_called_once_with()
        self.assertEqual(self.clock.elapsed_ms(), 500)
        self.assertIs(self.match.state, GameState.PAUSING)
        self.ended.assert_not_called()

    def test_exploration_pause_needs_the_current_stop_and_keeps_the_turn(self):
        self.start(ai=True, minimum=1000)
        before = self.identity()
        old = self.black.turns[-1]
        self.now = .25
        self.assertTrue(self.match.pause())
        stop = self.match.stopping_search
        self.assertEqual(stop.request, old)
        self.assertIs(self.match.state, GameState.PAUSING)
        self.assertFalse(self.match.resume())
        self.assertFalse(self.match.pause())
        self.assertFalse(self.match.submit_ai_move(old, FIRST_MOVE))
        self.assertFalse(self.match.submit_ai_resignation(old))
        self.assertFalse(self.match.complete_pause(replace(stop, generation=stop.generation + 1)))
        self.now = 4.0
        self.assertTrue(self.match.complete_pause(stop))
        self.assertFalse(self.match.complete_pause(stop))
        self.assertTrue(self.match.resume())
        self.assertFalse(self.match.resume())
        new = self.black.turns[-1]
        self.assertEqual((new.match_id, new.side), (old.match_id, old.side))
        self.assertEqual(new.search_id, old.search_id + 1)
        self.assertEqual(self.identity(), before)
        self.assertFalse(self.match.submit_ai_error(old, "遅着"))
        self.assertTrue(self.match.submit_ai_move(new, FIRST_MOVE))
        self.assertEqual(self.clock.elapsed_ms(), 250)
        self.assertEqual(self.timer.calls[-1][0], 750)
        self.now = 4.75
        self.timer.active()
        self.moves.assert_called_once()
        self.ended.assert_not_called()

    def test_pending_move_and_its_clock_freeze_survive_while_old_timer_is_rejected(self):
        self.start(ai=True, minimum=1000, mode="increment")
        before = self.identity()
        request = self.black.turns[-1]
        self.now = .125
        self.assertTrue(self.match.submit_ai_move(request, FIRST_MOVE))
        old_timer = self.timer.active
        self.now = .25
        self.assertTrue(self.match.pause())
        self.assertIsNone(self.match.stopping_search)
        self.now = 8.0
        old_timer()
        self.assertTrue(self.match.resume())
        self.assertEqual(self.timer.calls[-1][0], 750)
        new_timer = self.timer.active
        self.assertIs(self.match._pending_ai_move.request, request)
        self.assertEqual(self.identity(), before)
        self.assertEqual(self.clock.elapsed_ms(), 125)
        self.now = 8.75
        old_timer()
        self.assertIs(self.timer.active, new_timer)
        self.moves.assert_not_called()
        new_timer()
        new_timer()
        self.assertEqual(self.clock.remaining_ms["black"], 375)
        self.assertEqual(self.black.turns, [request])
        self.moves.assert_called_once_with("black", FIRST_MOVE)

    def test_zero_wait_after_pause_is_queued_and_last_placement_commits_once(self):
        position = Position()
        for ply in range(11):
            piece = "KGSNLR"[ply // 2]
            rank = "f" if ply % 2 == 0 else "a"
            self.assertTrue(position.do_move(Move(None, f"{ply // 2 + 1}{rank}", drop_piece=piece)))
        self.start(ai=True, minimum=1000, position=position)
        last = Move(None, "6a", drop_piece="R")
        self.now = .125
        self.assertTrue(self.match.submit_ai_move(self.white.turns[-1], last))
        self.now = 1.0
        self.assertTrue(self.match.pause())
        self.assertEqual(position.get_hand_count("white", "B"), 1)
        self.assertIsNone(self.match.battle_start)
        self.now = 5.0
        self.assertTrue(self.match.resume())
        self.assertEqual(self.timer.calls[-1][0], 0)
        self.assertEqual(position.phase, "配置")
        callback = self.timer.active
        callback()
        callback()
        self.assertEqual(position.phase, "対局")
        self.assertEqual(position.get_hand_count("white", "B"), 0)
        self.assertEqual(self.match.battle_start.history_boundary, 12)
        self.moves.assert_called_once_with("white", last)

    def test_current_stop_failure_ends_once_and_clears_stop_identity(self):
        self.start(ai=True)
        self.assertTrue(self.match.pause())
        stop = self.match.stopping_search
        self.assertFalse(self.match.submit_ai_error(replace(stop.request, search_id=0), "旧通知"))
        self.assertTrue(self.match.submit_ai_error(stop.request, "停止失敗"))
        self.assertIs(self.match.result.reason, EndReason.ENGINE_ERROR)
        self.assertIsNone(self.match.stopping_search)
        self.assertFalse(self.match.complete_pause(stop))
        self.assertFalse(self.match.resume())
        self.ended.assert_called_once()

    def test_interruption_abandons_a_paused_pending_move_without_settlement(self):
        self.start(ai=True, minimum=1000, mode="increment")
        committed = self.clock.snapshot_remaining()
        self.now = .125
        self.assertTrue(self.match.submit_ai_move(self.black.turns[-1], FIRST_MOVE))
        old_timer = self.timer.active
        self.assertTrue(self.match.pause())
        self.match.interrupt("中断")
        self.now = 5.0
        old_timer()
        self.assertIsNone(self.match._pending_ai_move)
        self.assertIsNone(self.clock.current_side)
        self.assertEqual(self.clock.snapshot_remaining(), committed)
        self.assertFalse(self.match.resume())
        self.assertEqual(self.match.position.move_history, [])
        self.moves.assert_not_called()
        self.ended.assert_called_once()


class GamePauseResumeTest(unittest.TestCase):
    def test_promotion_is_cleared_and_guarded_operations_do_not_change_the_game(self):
        show, hide = Mock(), Mock()
        controller = GameController(object(), promotion_request_callback=show, promotion_clear_callback=hide)
        controller.new_game(position_for({"6f": "K", "1a": "k", "2c": "P"}))
        controller.handle_square_clicked("2c")
        controller.handle_square_clicked("2b")
        show.assert_called_once_with("2b")
        turn = controller.human_turn_to_resign()
        self.assertIsNotNone(turn)
        self.assertTrue(controller.pause_match())
        self.assertTrue(controller.can_resume_match())
        self.assertFalse(controller.black_player.has_selection)
        hide.assert_called()
        self.assertIsNotNone(controller.replay_unavailable(current_match=True))
        self.assertIsNotNone(controller.replay_unavailable())
        self.assertIsNone(controller.save_unavailable())
        controller.handle_promotion_choice(True)
        controller.undo_move()
        controller.handle_square_clicked("2c")
        self.assertFalse(controller.black_player.has_selection)
        self.assertFalse(controller.resign(turn))
        self.assertTrue(controller.resume_match())
        controller.handle_promotion_choice(True)
        self.assertFalse(controller.resign(turn))
        self.assertFalse(controller.position.move_history)
        controller.handle_square_clicked("2c")
        controller.handle_square_clicked("2b")
        controller.handle_promotion_choice(True)
        self.assertEqual(controller.position.move_history, [Move("2c", "2b", promote=True)])

    def test_no_save_or_result_on_pause_and_regular_interruption_saves_once(self):
        autosave, result = Mock(), Mock()
        controller = GameController(object(), on_autosave=autosave, on_game_result=result)
        with TemporaryDirectory() as folder:
            controller.new_game_from_settings({"time_mode": "byoyomi", "byoyomi_ms": 500,
                                               "autosave": AutosaveSettings(True, Path(folder), interrupted=True)})
            for ply in range(12):
                piece = "KGSNLR"[ply // 2]
                rank = "f" if ply % 2 == 0 else "a"
                self.assertTrue(controller.submit_human_move(Move(None, f"{ply // 2 + 1}{rank}", drop_piece=piece)))
            # The first configured game replaces the app's unstarted board.
            result.reset_mock()
            self.assertTrue(controller.pause_match())
            autosave.assert_not_called()
            result.assert_not_called()
            self.assertFalse(controller.rematch_pending)
            self.assertIsNone(controller.game_result)
            self.assertIsNotNone(controller.capture_game_record().record.metadata.clock_snapshot.visible_side)
            controller.interrupt_match()
            controller.interrupt_match()
            autosave.assert_called_once()
            result.assert_called_once()
            saved = autosave.call_args.args[0]
            self.assertEqual(saved.plies, 0)
            self.assertIsNotNone(saved.captured)
            self.assertIs(controller.match_controller.result.reason, EndReason.INTERRUPTED)
            self.assertFalse(controller.resume_match())
