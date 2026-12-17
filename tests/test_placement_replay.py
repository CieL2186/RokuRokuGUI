from dataclasses import replace
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from source.core.position import Position
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_writer import Ki2SavePlan, PlacementOutputFormat, save_ki2
from source.kifu.placement_file import load_placement_file
from source.kifu.replay import ReplayCancelled, ReplayPreparationError, ReplaySession, prepare_replay
from test_ki2_reader import standard_document
from test_placement_files import battle_capture, placement_capture
from test_placement_record import standard_moves


class PlacementReplayTest(unittest.TestCase):
    def test_complete_replay_has_every_frame_once_for_all_major_piece_choices(self):
        for black, white in product("RB", repeat=2):
            with self.subTest(black=black, white=white):
                placement = standard_moves(black, white)
                captured = battle_capture(placement, advance=True)
                prepared = prepare_replay(captured)
                session = ReplaySession(prepared)
                self.assertEqual((prepared.placement_plies, session.total_plies, len(prepared.frames)), (12, 13, 14))
                self.assertEqual(captured.record.plies, 1)
                self.assertEqual(prepared.move_labels, (
                    "▲１六玉", "△１一玉", "▲２六金", "△２一金", "▲３六銀", "△３一銀",
                    "▲４六桂", "△４一桂", "▲５六香", "△５一香",
                    "▲６六" + ("飛" if black == "R" else "角"), "△６一" + ("飛" if white == "R" else "角"),
                    "▲６四歩",
                ))
                initial = Position(keep_undo=False)
                moves = [move.to_move() for move in placement] + list(captured.record.moves)
                expected = [(initial.get_board(), initial.get_hands(), initial.side_to_move, None)]
                for move in moves:
                    self.assertTrue(initial.do_move(move))
                    expected.append((initial.get_board(), initial.get_hands(), initial.side_to_move, move))
                with patch.object(Position, "do_move", side_effect=AssertionError("unexpected reapplication")):
                    for ply in (*range(14), *range(13, -1, -1), 11, 12, 13, 12, 0):
                        session.seek(ply)
                        self.assertEqual((session.frame.board_for_display(), session.frame.hands_for_display(),
                                          session.frame.side_to_move, session.last_move), expected[ply])
                        self.assertEqual(session.phase, "配置" if ply < 12 else "対局")
                        self.assertEqual(session.phase_ply, ply if ply < 12 else ply - 12)
                self.assertEqual(prepared.frames[12].board_for_display(),
                                 captured.record.initial_position.to_position().board)
                self.assertEqual(prepared.frames[10].hands_for_display(),
                                 {side: {"R": 1, "B": 1} for side in ("black", "white")})
                self.assertEqual(prepared.frames[11].hands_for_display(), {"black": {}, "white": {"R": 1, "B": 1}})
                self.assertEqual(prepared.frames[12].hands_for_display(), {"black": {}, "white": {}})

    def test_partial_files_keep_zero_one_and_eleven_frame_endpoints(self):
        with TemporaryDirectory() as directory:
            for count in (0, 1, 11):
                with self.subTest(count=count):
                    captured = placement_capture(standard_moves()[:count])
                    plan = Ki2SavePlan(captured, Path(directory, f"prefix-{count}.rrkifu"), PlacementOutputFormat.JSON)
                    save_ki2(plan)
                    loaded = load_placement_file(plan.destination)
                    session = ReplaySession(prepare_replay(loaded))
                    self.assertEqual((session.ply, session.total_plies, session.phase_ply), (0, count, 0))
                    self.assertEqual(session.frame.hands_for_display()["black"]["K"], 1)
                    self.assertIsNone(session.last_move)
                    self.assertEqual(session.last(), count > 0)
                    self.assertEqual((session.phase, session.phase_ply), ("配置", count))
                    expected = captured.record.placement.to_position()
                    self.assertEqual(session.frame.board_for_display(), expected.board)
                    self.assertEqual(session.frame.hands_for_display(), expected.hands)
                    self.assertEqual(session.frame.side_to_move, expected.side_to_move)
                    self.assertFalse(session.step(1))
                    self.assertIs(session.prepared.source, loaded)

    def test_v2_reloads_distinct_histories_with_same_zero_battle_position(self):
        original = standard_moves()
        orderings = original, original[-2:] + original[:-2]
        sessions = []
        with TemporaryDirectory() as directory:
            for i, moves in enumerate(orderings):
                plan = Ki2SavePlan(battle_capture(moves), Path(directory, f"order-{i}.ki2"))
                save_ki2(plan)
                session = ReplaySession(prepare_replay(load_ki2(plan.destination)))
                self.assertEqual(session.prepared.record.plies, 0)
                self.assertEqual(session.total_plies, 12)
                self.assertTrue(session.last())
                self.assertEqual((session.phase, session.phase_ply), ("対局", 0))
                self.assertEqual(session.last_move, moves[-1].to_move())
                sessions.append(session)
        self.assertEqual(sessions[0].frame, sessions[1].frame)
        self.assertNotEqual(sessions[0].last_move, sessions[1].last_move)
        for session in sessions:
            session.seek(1)
        self.assertNotEqual(sessions[0].frame, sessions[1].frame)

    def test_legacy_has_battle_zero_without_placement_frames(self):
        source = parse_ki2(standard_document(moves="▲６四歩"))
        session = ReplaySession(prepare_replay(source))
        self.assertIsNone(session.prepared.placement_plies)
        self.assertEqual((session.total_plies, session.phase, session.phase_ply), (1, "対局", 0))
        self.assertEqual(session.frame.board_for_display(), source.record.initial_position.to_position().board)
        self.assertIsNone(session.last_move)

    def test_placement_preparation_checks_cancellation_and_final_position_key(self):
        source = placement_capture(standard_moves()[:11])
        checks = iter(range(4))
        with self.assertRaises(ReplayCancelled):
            prepare_replay(source, cancelled=lambda: next(checks) == 3)
        with self.assertRaises(ReplayPreparationError) as caught:
            prepare_replay(replace(source, position_key=placement_capture(()).position_key))
        self.assertEqual(caught.exception.ply, 11)
