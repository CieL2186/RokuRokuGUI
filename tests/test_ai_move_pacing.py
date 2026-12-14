import unittest
from unittest.mock import Mock, patch

from source.controller.match_clock import MatchClock
from source.controller.match_controller import EndReason, GameState, MatchController
from source.core.move import Move
from source.core.position import Position
from test_match_search import FIRST_MOVE, Player
from test_repetition import position_for


class ManualTimer:
    def __init__(self):
        self.calls = []
        self.active = None

    def arm(self, delay, notify):
        self.calls.append((delay, notify))
        self.active = notify

        def cancel():
            if self.active is notify:
                self.active = None

        return cancel


class AiMovePacingTest(unittest.TestCase):
    def start(self, minimum=1000, *, mode="none", lose=True, black_ai=True, white_ai=False,
              defer=False, position=None):
        self.now = 0.0
        self.timer = ManualTimer()
        self.moves = Mock()
        self.timer_at_end = []
        self.match = MatchController(
            now=lambda: self.now, schedule_ai_move=self.timer.arm, on_move_played=self.moves,
            on_end_committed=lambda *_: self.timer_at_end.append(self.timer.active),
        )
        self.black, self.white = Player(not black_ai), Player(not white_ai)
        self.match.setup_players(self.black, self.white)
        self.clock = MatchClock({"time_mode": mode, "lose_on_time": lose,
                                 "byoyomi_ms": 500, "increment_ms": 200}, now=lambda: self.now)
        self.clock.remaining_ms.update(black=300 if mode == "increment" else 500, white=3000)
        self.match.set_match_clock(self.clock)
        self.match.new_game(position, defer_start=defer, ai_move_min_ms=minimum)

    def submit(self, move=FIRST_MOVE):
        return self.match.submit_ai_move(self.match._active_search, move)

    def test_minimum_presets_and_early_timer(self):
        for minimum in (500, 1000, 2000, 3000):
            with self.subTest(minimum=minimum):
                self.start(minimum)
                self.now = 0.125
                self.assertTrue(self.submit())
                self.assertIs(self.match.state, GameState.WAIT_AI_MOVE)
                self.assertEqual(self.timer.calls[0][0], minimum - 125)
                self.now = minimum / 1000 - 0.00025
                self.timer.active()
                self.assertEqual(self.timer.calls[-1][0], 1)
                self.assertFalse(self.match.position.move_history)
                self.now = minimum / 1000
                self.timer.active()
                self.assertIsNone(self.timer.active)
                self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
                self.moves.assert_called_once_with("black", FIRST_MOVE)

    def test_zero_equal_and_late_are_immediate(self):
        for minimum, now in ((0, .125), (1000, 1.0), (1000, 1.5)):
            with self.subTest(minimum=minimum, now=now):
                self.start(minimum)
                self.now = now
                self.assertTrue(self.submit())
                self.assertEqual(self.timer.calls, [])
                self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
                self.assertEqual(self.clock.turn_started_at, now)

    def test_preparation_excluded_without_clock_and_human_turn_unpaced(self):
        self.start(defer=True, black_ai=False, white_ai=True)
        self.match.set_match_clock(None)
        self.now = 8.0
        self.assertFalse(self.black.turns)
        self.match.complete_preparation()
        self.assertTrue(self.match.submit_move(FIRST_MOVE))
        self.assertFalse(self.timer.calls)
        self.now = 8.125
        self.assertTrue(self.submit(Move(None, "6a", drop_piece="K")))
        self.assertEqual(self.timer.calls[0][0], 875)
        self.now = 9.0
        self.timer.active()
        self.assertEqual(len(self.match.position.move_history), 2)
        self.assertIs(self.match.state, GameState.WAIT_HUMAN)

    def test_human_vs_human_and_default_ai_use_no_timer(self):
        self.start(3000, black_ai=False)
        self.assertTrue(self.match.submit_move(FIRST_MOVE))
        self.assertTrue(self.match.submit_move(Move(None, "6a", drop_piece="K")))
        self.assertFalse(self.timer.calls)
        self.match.setup_players(Player(False), Player(False))
        self.match.new_game()
        self.assertTrue(self.submit())
        self.assertFalse(self.timer.calls)

    def test_balance_display_and_single_settlement_for_each_clock(self):
        cases = (("main_time", 375, 375), ("byoyomi", 375, 500),
                 ("increment", 375, 375), ("none", None, 500))
        for mode, visible, settled in cases:
            with self.subTest(mode=mode):
                self.start(mode=mode, white_ai=True)
                before = self.clock.snapshot_remaining()
                self.now = .125
                self.assertTrue(self.submit())
                notify = self.timer.active
                self.now = 1.25
                self.assertFalse(self.match.check_timeout())
                self.assertEqual(self.clock.visible_remaining_ms("black"), visible)
                self.assertEqual(self.clock.current_side, "black")
                self.assertEqual(self.clock.turn_started_at, 0.0)
                self.assertEqual(self.clock.snapshot_remaining(), before)
                self.assertFalse(self.match._clock_history)
                # Reenter the timer during the move notification.
                self.moves.side_effect = lambda *_: notify()
                notify()
                notify()
                self.assertEqual(self.clock.remaining_ms["black"], settled)
                self.assertEqual(self.match._clock_history, [before])
                self.assertEqual(self.clock.current_side, "white")
                self.assertEqual(self.clock.turn_started_at, 1.25)
                self.assertEqual(self.clock.elapsed_ms(), 0)
                self.assertEqual(len(self.white.turns), 1)
                self.moves.assert_called_once()

    def test_timeout_budget_equality_and_overrun_with_time_losses_on_and_off(self):
        cases = ((.5, True, None), (.501, True, EndReason.TIMEOUT), (.501, False, None))
        for now, lose, ending in cases:
            with self.subTest(now=now, lose=lose):
                self.start(mode="main_time", lose=lose)
                self.now = now
                if ending is not None:
                    self.assertFalse(self.submit())
                    self.assertIs(self.match.result.reason, ending)
                    self.assertFalse(self.timer.calls)
                else:
                    self.assertTrue(self.submit())
                    self.now = 1.0
                    self.timer.active()
                    self.assertEqual(self.clock.remaining_ms["black"], 0)
                    self.assertEqual(len(self.match.position.move_history), 1)

    def test_validation_time_counts_but_commit_time_does_not(self):
        for accepted_at, ending in ((.5, None), (.501, EndReason.TIMEOUT)):
            with self.subTest(accepted_at=accepted_at):
                self.start(mode="main_time")
                is_legal = self.match.position.is_legal_move

                def validate(move):
                    self.now = accepted_at
                    return is_legal(move)

                self.now = .25
                with patch.object(self.match.position, "is_legal_move", side_effect=validate):
                    self.assertEqual(self.submit(), ending is None)
                if ending is not None:
                    self.assertIs(self.match.result.reason, ending)
                    self.assertFalse(self.match.position.move_history)
                    self.assertFalse(self.timer.calls)
                else:
                    apply = self.match.position.do_move

                    def commit(move):
                        self.now = 2.0
                        return apply(move)

                    self.now = 1.0
                    with patch.object(self.match.position, "do_move", side_effect=commit):
                        self.timer.active()
                    self.assertEqual(self.clock.remaining_ms["black"], 0)
                    self.assertEqual(self.clock.turn_started_at, 2.0)
                    self.assertIsNone(self.match.result)

    def test_paced_result_at_minimum_settles_with_accepted_sample_without_timer(self):
        self.start(500, mode="main_time")
        apply = self.match.position.do_move

        def commit(move):
            self.now = 0.75
            return apply(move)

        self.now = .5
        with patch.object(self.match.position, "do_move", side_effect=commit):
            self.assertTrue(self.submit())
        self.assertFalse(self.timer.calls)
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
        self.assertEqual(self.clock.remaining_ms["black"], 0)
        self.assertEqual(self.clock.turn_started_at, .75)

    def test_old_notifications_and_turn_inputs_are_rejected(self):
        self.start(white_ai=True)
        old_request = self.match._active_search
        self.assertTrue(self.submit())
        old_notify = self.timer.active
        revision = self.match.revision
        self.assertFalse(self.match.undo_move())
        self.assertFalse(self.match.submit_move(FIRST_MOVE))
        self.assertFalse(self.match.submit_ai_move(old_request, FIRST_MOVE))
        self.assertFalse(self.match.submit_ai_error(old_request, "old"))
        self.assertFalse(self.match.submit_ai_resignation(old_request))
        self.assertIsNone(self.match.human_turn())
        self.assertEqual(self.match.revision, revision)
        self.assertIs(self.timer.active, old_notify)

        same_position = self.match.position.repetition_key()
        self.match.new_game(ai_move_min_ms=1000)
        self.assertEqual(self.match.position.repetition_key(), same_position)
        self.assertFalse(self.match.submit_ai_move(old_request, FIRST_MOVE))
        self.assertTrue(self.submit())
        new_notify = self.timer.active
        self.now = 1.0
        old_notify()
        self.assertIs(self.timer.active, new_notify)
        self.assertFalse(self.match.position.move_history)
        new_notify()
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])

    def test_changed_revision_or_phase_invalidates_pending_move(self):
        for attribute in ("revision", "phase"):
            with self.subTest(attribute=attribute):
                self.start(mode="increment")
                self.assertTrue(self.submit())
                if attribute == "revision":
                    self.match._revision += 1
                else:
                    self.match.position.phase = "対局"
                self.now = 1.0
                self.timer.active()
                self.assertIs(self.match.result.reason, EndReason.INTERNAL_ERROR)
                self.assertFalse(self.match.position.move_history)
                self.assertEqual(self.clock.remaining_ms["black"], 300)
                self.assertEqual(self.timer_at_end, [None])

    def test_old_notice_is_rejected_on_return_to_same_position_in_same_match(self):
        position = position_for({"6f": "K", "1a": "k"})
        self.start(500, position=position, white_ai=True)
        key, match_id = position.repetition_key(), self.match.match_id
        first_request = self.match._active_search
        cycle = (Move("6f", "5f"), Move("1a", "2a"), Move("5f", "6f"), Move("2a", "1a"))
        stale = None
        for move in cycle:
            self.assertTrue(self.submit(move))
            if stale is None:
                stale = self.timer.active
            self.now += .5
            self.timer.active()
        self.assertEqual(position.repetition_key(), key)
        self.assertEqual(self.match.match_id, match_id)
        self.assertFalse(self.match.submit_ai_move(first_request, cycle[0]))
        self.assertTrue(self.submit(cycle[0]))
        current = self.timer.active
        self.now += .5
        stale()
        self.assertIs(self.timer.active, current)
        self.assertEqual(len(position.move_history), 4)
        current()
        self.assertEqual(len(position.move_history), 5)

    def test_abort_discards_frozen_time_and_undo_restores_committed_snapshot(self):
        self.start(mode="increment", white_ai=True)
        before = self.clock.snapshot_remaining()
        self.now = .125
        self.assertTrue(self.submit())
        self.now = 1.0
        self.timer.active()
        self.now = 1.125
        self.assertTrue(self.submit(Move(None, "6a", drop_piece="K")))
        stale = self.timer.active
        self.match.interrupt("test")
        self.assertEqual(self.timer_at_end, [None])
        self.assertEqual(self.clock.remaining_ms["white"], before["white"])
        self.assertEqual(self.clock.elapsed_ms(), 0)
        self.assertEqual(self.match.position.move_history, [FIRST_MOVE])
        self.assertTrue(self.match.undo_move())
        self.assertEqual(self.clock.snapshot_remaining(), before)
        self.now = 2.0
        stale()
        self.assertFalse(self.match.position.move_history)

    def test_non_moves_and_illegal_results_do_not_wait(self):
        for kind, reason in (("illegal", EndReason.ILLEGAL_MOVE), ("resign", EndReason.RESIGNATION),
                             ("error", EndReason.ENGINE_ERROR), ("exception", EndReason.INTERNAL_ERROR)):
            with self.subTest(kind=kind):
                self.start()
                request = self.match._active_search
                if kind == "illegal":
                    self.assertFalse(self.submit(Move(None, "1a", drop_piece="K")))
                elif kind == "resign":
                    self.assertTrue(self.match.submit_ai_resignation(request))
                elif kind == "error":
                    self.assertTrue(self.match.submit_ai_error(request, "bad bestmove"))
                else:
                    with patch.object(self.match.position, "is_legal_move", side_effect=RuntimeError):
                        self.assertFalse(self.submit())
                self.assertIs(self.match.result.reason, reason)
                self.assertFalse(self.timer.calls)
                self.assertFalse(self.match.position.move_history)

    def test_last_placement_commits_big_piece_exclusion_and_battle_start_once(self):
        position = Position()
        for ply in range(11):
            piece = "KGSNLR"[ply // 2]
            rank = "f" if ply % 2 == 0 else "a"
            self.assertTrue(position.do_move(Move(None, f"{ply // 2 + 1}{rank}", drop_piece=piece)))
        self.start(position=position, white_ai=True, mode="byoyomi")
        revision, key, command = self.match.revision, position.repetition_key(), self.match.get_position_command()
        self.now = .125
        self.assertTrue(self.submit(Move(None, "6a", drop_piece="R")))
        self.assertEqual(position.phase, "配置")
        self.assertEqual(position.get_hand_count("white", "B"), 1)
        self.assertEqual(position.repetition_key(), key)
        self.assertEqual(self.match.get_position_command(), command)
        self.assertEqual(self.match.revision, revision)
        self.assertIsNone(self.match.battle_start)
        self.assertFalse(self.match.repetition_history)
        self.moves.assert_not_called()
        self.now = 1.0
        with patch.object(self.clock, "start_turn", wraps=self.clock.start_turn) as start:
            self.timer.active()
        start.assert_called_once_with("black", started_at=1.0, now=self.match._now)
        self.assertEqual(position.phase, "対局")
        self.assertEqual(position.get_hand_count("white", "B"), 0)
        self.assertEqual(self.match.battle_start.history_boundary, 12)
        self.assertEqual(self.match.get_position_command(), command + " R*6a")
        self.assertEqual(len(self.match.repetition_history), 1)
        self.assertEqual(self.clock.turn_started_at, 1.0)
        self.moves.assert_called_once()
