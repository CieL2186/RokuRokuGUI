from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import gc
import unittest
from unittest.mock import patch
import weakref

from source.core.move import Move
from source.core.position import Position
from source.kifu.ki2_reader import parse_ki2
from source.kifu.ki2_writer import Ki2SavePlan
from source.kifu.live_record import CapturedGameRecord
from source.kifu.model import GameRecord
from source.kifu.notation import format_move
from source.kifu.replay import ReplayCancelled, ReplayPreparationError, ReplaySession, prepare_replay
from test_ki2_reader import artificial_document, cycle_document, metadata, standard_document


class ReplayTest(unittest.TestCase):
    def test_zero_ply_preserves_white_hand_promoted_piece_and_recorded_result(self):
        loaded = parse_ki2(artificial_document(
            {"3c": "+p"}, side="white", hand={"P": 2}, result="まで0手で後手の勝ち",
        ))
        session = ReplaySession(prepare_replay(loaded))
        self.assertEqual((session.ply, session.total_plies, session.promotion_ranks), (0, 0, 2))
        self.assertEqual(session.frame.side_to_move, "white")
        self.assertEqual(session.frame.board_for_display()["3c"], "+p")
        self.assertEqual(session.frame.hands_for_display()["white"]["P"], 11)
        self.assertIsNone(session.last_move)
        self.assertIs(session.prepared.source, loaded)
        self.assertIs(session.prepared.record.result, loaded.record.result)
        for operation in (session.first, session.last, lambda: session.step(-1), lambda: session.step(1)):
            self.assertFalse(operation())
        self.assertEqual(session.ply, 0)

    def test_single_white_move_and_out_of_bounds_preserve_current_frame(self):
        loaded = parse_ki2(standard_document(side="white", moves="△１三歩"))
        session = ReplaySession(prepare_replay(loaded))
        self.assertEqual(session.prepared.move_labels, ("△１三歩",))
        self.assertTrue(session.step(1))
        frame = session.frame
        for ply in (-1, 2, True):
            self.assertFalse(session.seek(ply))
            self.assertIs(session.frame, frame)
        self.assertEqual(frame.side_to_move, "black")
        self.assertEqual(session.last_move, Move("1b", "1c"))
        self.assertTrue(session.first())
        self.assertIsNone(session.last_move)

    def test_all_frames_forward_backward_and_random_with_no_reapplication(self):
        loaded = parse_ki2(cycle_document(30))
        prepared = prepare_replay(loaded)
        session = ReplaySession(prepared)
        position = loaded.record.initial_position.to_position()
        expected = [(position.get_board(), position.get_hands(), position.side_to_move, None)]
        for move in loaded.record.moves:
            self.assertTrue(position.do_move(move))
            expected.append((position.get_board(), position.get_hands(), position.side_to_move, move))
        with patch.object(Position, "do_move", side_effect=AssertionError("reapplied")):
            for ply in (*range(31), *range(30, -1, -1), 12, 3, 20, 6, 30):
                session.seek(ply)
                self.assertEqual((session.frame.board_for_display(), session.frame.hands_for_display(),
                                  session.frame.side_to_move, session.last_move), expected[ply])

    def test_capture_promotion_and_same_square(self):
        loaded = parse_ki2(artificial_document({"2c": "P", "2b": "g", "3a": "s"},
                                               moves="▲２二歩成 △同　銀"))
        session = ReplaySession(prepare_replay(loaded))
        self.assertEqual(session.prepared.move_labels, ("▲２二歩成", "△同　銀"))
        session.seek(1)
        self.assertEqual(session.frame.board_for_display()["2b"], "+P")
        self.assertEqual(session.frame.hands_for_display()["black"], {"G": 1})
        session.last()
        self.assertEqual(session.frame.board_for_display()["2b"], "s")
        self.assertEqual(session.frame.hands_for_display()["white"]["P"], 12)

    def test_drop_uses_move_and_decrements_hand(self):
        loaded = parse_ki2(artificial_document({"3e": "G"}, hand={"G": 1}, moves="▲３四金打"))
        session = ReplaySession(prepare_replay(loaded))
        self.assertEqual(session.prepared.move_labels, ("▲３四金打",))
        self.assertTrue(session.last())
        self.assertEqual(session.frame.hands_for_display()["black"], {})
        self.assertIsNone(session.last_move.from_square)
        self.assertEqual(session.frame.board_for_display()["3d"], "G")

    def test_viewer_explicit_nonpromotion_does_not_change_standard_formatter(self):
        loaded = parse_ki2(artificial_document({"2c": "P"}, moves="▲２二歩"))
        position = loaded.record.initial_position.to_position()
        self.assertEqual(format_move(position, loaded.record.moves[0]), "▲２二歩")
        self.assertEqual(prepare_replay(loaded).move_labels, ("▲２二歩不成",))
        forced = parse_ki2(artificial_document({"2b": "P"}, moves="▲２一歩成"))
        self.assertEqual(prepare_replay(forced).move_labels, ("▲２一歩成",))

    def test_frame_and_source_are_immutable_and_conversion_is_detached(self):
        loaded = parse_ki2(standard_document())
        ready = prepare_replay(loaded)
        frame = ready.frames[0]
        with self.assertRaises(FrozenInstanceError):
            frame.side_to_move = "white"
        with self.assertRaises(FrozenInstanceError):
            ready.frames = ()
        frame.board_for_display().clear()
        frame.hands_for_display()["black"]["P"] = 100
        self.assertEqual(len(frame.board_for_display()), 36)
        self.assertEqual(frame.hands_for_display()["black"], {})
        self.assertIs(ready.record, loaded.record)

    def test_cancellation_is_checked_before_start_during_moves_and_after_replay(self):
        loaded = parse_ki2(cycle_document(4))
        for cancel_at in (1, 3, 6, 7):
            with self.subTest(cancel_at=cancel_at):
                calls = iter(range(1, cancel_at + 1))
                with self.assertRaises(ReplayCancelled):
                    prepare_replay(loaded, cancelled=lambda: next(calls) == cancel_at)

    def test_illegal_move_reports_ply_and_terminal_key_or_facts_mismatch_is_refused(self):
        loaded = parse_ki2(standard_document(moves="▲６四歩"))
        invalid = replace(loaded, record=replace(loaded.record, moves=(Move("6e", "6c"),)))
        with self.assertRaises(ReplayPreparationError) as caught:
            prepare_replay(invalid)
        self.assertEqual(caught.exception.ply, 1)
        wrong_key = replace(loaded, facts=replace(loaded.facts, final_position_key=()))
        with self.assertRaisesRegex(ReplayPreparationError, "最終局面"):
            prepare_replay(wrong_key)
        wrong_facts = replace(loaded, facts=replace(loaded.facts, stalemate=True))
        with self.assertRaisesRegex(ReplayPreparationError, "盤面情報"):
            prepare_replay(wrong_facts)

    def test_capture_source_stays_complete_for_save_plan_and_releases_session(self):
        loaded = parse_ki2(cycle_document(4))
        source = CapturedGameRecord(loaded.record, loaded.facts.final_position_key, 4, 2)
        session = ReplaySession(prepare_replay(source), source.record.plies)
        session.step(-1)
        self.assertIs(Ki2SavePlan(session.prepared.source, Path("fixture.ki2")).source, source)
        self.assertEqual(session.prepared.record.plies, 4)
        ref = weakref.ref(session)
        del session
        gc.collect()
        self.assertIsNone(ref())

    def test_loaded_annotations_and_resave_restrictions_are_retained(self):
        text = standard_document(
            metadata=metadata({"extras": {"future": 123}}),
            headers="大会名：サンプル\n",
            moves="▲６四歩\n* 1手目のコメント",
        )
        loaded = parse_ki2(text)
        session = ReplaySession(prepare_replay(loaded))
        plan = Ki2SavePlan(session.prepared.source, Path("fixture.ki2"))
        self.assertIs(plan.source, loaded)
        self.assertEqual(len(loaded.annotations), 2)
        self.assertIsNotNone(loaded.metadata_source)
        self.assertFalse(loaded.can_resave)
        self.assertTrue(plan.omissions)

    def test_live_record_longer_than_ki2_limit_keeps_all_moves_and_frames(self):
        loaded = parse_ki2(cycle_document(4))
        record = GameRecord(loaded.record.initial_position, loaded.record.moves * 1251)
        source = CapturedGameRecord(record, loaded.facts.final_position_key, 1, 1)
        ready = prepare_replay(source)
        self.assertEqual(len(ready.frames), 5005)
        session = ReplaySession(ready)
        self.assertTrue(session.last())
        self.assertEqual(session.ply, 5004)
        self.assertEqual(session.frame, ready.frames[0])
