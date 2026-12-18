from dataclasses import FrozenInstanceError, replace
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from source.core.move import Move
from source.core.position import Position
from source.engine.search_info import SearchContext, SearchEngine
from source.engine.sfen import encode_sfen
from source.engine.usi_parser import USIIdentity, move_from_usi
from source.kifu.analysis_session import AnalysisSession
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_writer import Ki2SavePlan, PlacementOutputFormat, save_ki2
from source.kifu.live_record import CapturedGameRecord
from source.kifu.model import GameRecord, InitialPosition, PlacementHistory, PlacementMove, STANDARD_PLACEMENT_ORIGIN
from source.kifu.placement_file import load_placement_file
from source.kifu.pv import prepare_pv_replay
from source.kifu.replay import ReplaySession, prepare_replay
from test_ki2_reader import artificial_document, standard_document
from test_placement_files import battle_capture, placement_capture
from test_placement_record import standard_moves


DATA = Path(__file__).resolve().parents[1] / "stage4-results"
HISTORY = json.loads((DATA / "history.json").read_text(encoding="utf-8"))
MATE_HISTORY = json.loads((DATA / "nnue-mate-history.json").read_text(encoding="utf-8"))


def history_replay(ply=0, *, history=HISTORY, games_plies=16):
    placement_moves = []
    for index, token in enumerate(history[:12]):
        move = move_from_usi(token)
        placement_moves.append(PlacementMove("black" if index % 2 == 0 else "white", move.drop_piece, move.to_square))
    placement = PlacementHistory(STANDARD_PLACEMENT_ORIGIN, tuple(placement_moves))
    position = placement.to_position()
    initial = InitialPosition.from_state(position.board, position.hands, position.side_to_move)
    moves = tuple(move_from_usi(token) for token in history[12:games_plies])
    for move in moves:
        if not position.do_move(move):
            raise AssertionError(move)
    record = GameRecord(initial, moves, placement=placement)
    return ReplaySession(prepare_replay(CapturedGameRecord(record, position.repetition_key(), 1, 1)), ply)


def old_replay(text):
    return ReplaySession(prepare_replay(parse_ki2(text)))


def context(session):
    current = session.current
    return SearchContext(1, SearchEngine(1, USIIdentity()), current.position, current.confirmed_plies,
                         phase_ply=current.phase_ply + 1, analysis_position_id=current.identity)


class AnalysisSessionTest(unittest.TestCase):
    def test_standard_empty_position_and_independent_cursor(self):
        session = AnalysisSession()
        self.assertEqual(session.availability().target.position_command, "position startpos")
        self.assertEqual((session.current.position.phase, session.current.confirmed_plies, session.current.phase_ply),
                         ("配置", 0, 0))
        self.assertEqual(dict(session.current.position.black_hand)["K"], 1)
        self.assertIsNone(session.record)
        self.assertIsNone(session.current.position.previous_move)
        self.assertFalse(session.select_record_ply(1))
        view = session.current
        with self.assertRaises(FrozenInstanceError):
            view.phase_ply = 99
        view.position.to_position().board.clear()
        self.assertEqual(len(view.position.board), 36)

        replay = history_replay(5)
        detached = AnalysisSession(replay)
        replay.seek(13)
        self.assertEqual(detached.record_ply, 5)
        self.assertTrue(detached.select_record_ply(3))
        self.assertEqual(replay.ply, 13)
        self.assertIs(detached.source, replay.prepared.source)
        self.assertEqual(detached.record_history, tuple(map(move_from_usi, HISTORY[:3])))

    def test_v2_reload_all_placement_and_battle_frames_for_every_major_piece_combination(self):
        with TemporaryDirectory() as directory:
            for black, white in product("RB", repeat=2):
                with self.subTest(black=black, white=white):
                    moves = standard_moves(black, white)
                    plan = Ki2SavePlan(battle_capture(moves, advance=True), Path(directory, f"{black}{white}.ki2"))
                    save_ki2(plan)
                    loaded = load_ki2(plan.destination)
                    replay = ReplaySession(prepare_replay(loaded))
                    session = AnalysisSession(replay)
                    tokens = tuple(move.to_move().to_usi() for move in moves) + ("6e6d",)
                    for ply in (*range(14), 12, 11, 0, 13):
                        session.select_record_ply(ply)
                        replay.seek(ply)
                        view = session.current
                        target = session.availability().target
                        expected = "position startpos" + (" moves " + " ".join(tokens[:ply]) if ply else "")
                        self.assertEqual(target.position_command, expected)
                        self.assertEqual((view.confirmed_plies, view.phase_ply), (ply, ply - 12 if ply >= 12 else ply))
                        self.assertEqual(view.position.phase, replay.phase)
                        self.assertEqual(dict(view.position.board), replay.frame.board_for_display())
                        self.assertEqual(view.position.to_position().hands, replay.frame.hands_for_display())
                        self.assertEqual(view.position.side_to_move, replay.frame.side_to_move)
                        self.assertEqual(view.position.previous_move, replay.last_move)
                        self.assertEqual(target.position_id, view.identity)

    def test_rrkifu_variation_completes_placement_and_uses_actual_moves(self):
        with TemporaryDirectory() as directory:
            for count in (0, 1, 11):
                with self.subTest(count=count):
                    moves = standard_moves("B", "R")
                    path = Path(directory, f"{count}.rrkifu")
                    save_ki2(Ki2SavePlan(placement_capture(moves[:count]), path, PlacementOutputFormat.JSON))
                    replay = ReplaySession(prepare_replay(load_placement_file(path)), count)
                    session = AnalysisSession(replay)
                    for move in moves[count:]:
                        self.assertTrue(session.apply_move(move.to_move()))
                    self.assertEqual(session.current.position.phase, "対局")
                    self.assertEqual((session.current.confirmed_plies, session.current.phase_ply), (12, 0))
                    self.assertEqual(session.current.position.to_position().hands, {"black": {}, "white": {}})
                    self.assertEqual(session.availability().target.position_command,
                                     "position startpos moves " + " ".join(move.to_move().to_usi() for move in moves))
                    self.assertEqual(replay.total_plies, count)

    def test_legacy_uses_only_sfen_and_recorded_battle_and_variation_moves(self):
        replay = old_replay(standard_document(moves="▲６四歩 △１三歩"))
        session = AnalysisSession(replay)
        base = "position sfen kgsnlb/pppppp/6/6/PPPPPP/KGSNLR b - 13"
        self.assertEqual(session.availability().target.position_command, base)
        self.assertEqual((session.current.record_ply, session.current.confirmed_plies, session.current.phase_ply), (0, 12, 0))
        self.assertFalse(session.select_record_ply(-1))
        session.select_record_ply(1)
        self.assertTrue(session.apply_move(Move("2b", "2c")))
        target = session.availability().target
        self.assertEqual(target.position_command, base + " moves 6e6d 2b2c")
        self.assertEqual((target.confirmed_plies, target.phase_ply), (14, 3))
        self.assertEqual(session.record_history, (Move("6e", "6d"),))
        self.assertEqual(replay.ply, 0)
        self.assertEqual(replay.prepared.record.moves[-1], Move("1b", "1c"))

    def test_legacy_unknown_origin_can_be_viewed_but_has_no_engine_command(self):
        for text in (standard_document(side="white"), artificial_document({"3c": "+p"})):
            with self.subTest(text=text):
                session = AnalysisSession(old_replay(text))
                self.assertIsNone(session.current.confirmed_plies)
                self.assertIsNone(session.availability().target)
                self.assertIsNone(session.availability().position_command)
                self.assertIn("開始手数", session.availability().reason)
                self.assertTrue(session.current.has_legal_moves)

    def test_sfen_can_encode_both_sides_promoted_pieces_empty_squares_and_hands(self):
        position = old_replay(artificial_document({"3c": "+p", "2d": "+R"}, side="white", hand={"P": 2})).frame
        restored = Position.from_battle_state(position.board_for_display(), position.hands_for_display(), "white")
        self.assertEqual(encode_sfen(restored, 48), "5k/6/3+p2/4+R1/6/K5 w b2g2s2n2l11p 48")
        with self.assertRaises(ValueError):
            encode_sfen(restored, 0)

    def test_rook_bishop_exclusion_and_twelve_step_transition_on_variation(self):
        for black, white in product("RB", repeat=2):
            with self.subTest(black=black, white=white):
                session = AnalysisSession(history_replay(10))
                self.assertTrue(session.apply_move(Move(None, "6f", drop_piece=black)))
                self.assertEqual((session.current.position.phase, session.current.phase_ply), ("配置", 11))
                self.assertEqual(session.current.position.black_hand, ())
                self.assertTrue(session.apply_move(Move(None, "6a", drop_piece=white)))
                final = session.current
                self.assertEqual((final.position.phase, final.phase_ply, final.position.side_to_move), ("対局", 0, "black"))
                self.assertEqual(final.position.white_hand, ())
                self.assertTrue(session.step_variation(-1))
                self.assertEqual(dict(session.current.position.white_hand), {"R": 1, "B": 1})
                self.assertTrue(session.step_variation(1))
                self.assertEqual(session.current.position, final.position)

    def test_variation_cursor_reuses_existing_continuation_replaces_alternative_and_clears_at_new_record_ply(self):
        session = AnalysisSession(history_replay(12))
        first, second = Move("6e", "6d"), Move("1b", "1c")
        self.assertTrue(session.apply_move(first))
        self.assertTrue(session.apply_move(second))
        self.assertTrue(session.return_to_origin())
        self.assertEqual(session.variation, (first, second))
        self.assertTrue(session.apply_move(first))
        self.assertEqual(session.variation, (first, second))
        self.assertTrue(session.step_variation(1))
        self.assertTrue(session.step_variation(-1))
        alternative = Move("2b", "2c")
        self.assertTrue(session.apply_move(alternative))
        self.assertEqual(session.variation, (first, alternative))
        self.assertFalse(session.step_variation(1))
        self.assertTrue(session.select_record_ply(13))
        self.assertEqual(session.variation, ())
        self.assertEqual(session.current.position.previous_move, first)

    def test_illegal_moves_keep_identity_history_and_search_target(self):
        session = AnalysisSession(history_replay(12))
        original, available = session.current, session.availability()
        for move in (Move("6e", "6c"), Move("1b", "1c"), Move(None, "2c", drop_piece="P"),
                     Move("6e", "6d", promote=True)):
            self.assertFalse(session.apply_move(move))
            self.assertIs(session.current, original)
            self.assertIs(session.availability(), available)
        self.assertEqual(session.variation, ())

        checked = AnalysisSession(old_replay(artificial_document({"6a": "r", "1e": "P"})))
        self.assertTrue(checked.current.position.to_position().is_in_check())
        self.assertFalse(checked.apply_move(Move("1e", "1d")))
        self.assertEqual(checked.variation, ())

    def test_promotion_decline_capture_and_drop_use_detached_legal_position(self):
        replay = old_replay(artificial_document({"2c": "P", "2b": "g", "3a": "s"}))
        session = AnalysisSession(replay)
        self.assertTrue(session.apply_move(Move("2c", "2b", promote=True)))
        self.assertEqual(dict(session.current.position.board)["2b"], "+P")
        self.assertEqual(dict(session.current.position.black_hand), {"G": 1})
        self.assertTrue(session.apply_move(Move("3a", "2b")))
        self.assertEqual(dict(session.current.position.white_hand)["P"], 12)
        self.assertTrue(session.apply_move(Move(None, "3d", drop_piece="G")))
        self.assertEqual(dict(session.current.position.board)["3d"], "G")
        self.assertEqual(session.current.position.black_hand, ())
        self.assertTrue(session.return_to_origin())
        self.assertTrue(session.apply_move(Move("2c", "2b")))
        self.assertEqual(dict(session.current.position.board)["2b"], "P")
        self.assertEqual(len(session.variation), 1)
        self.assertEqual(replay.frame.board_for_display()["2b"], "g")

    def test_same_position_with_different_paths_keeps_the_history_and_identifier(self):
        session = AnalysisSession(history_replay(16))
        cycle = ("6e5d", "5a4b", "5d6e", "4b5a")
        commands = []
        views = []
        for _ in range(2):
            for token in cycle:
                self.assertTrue(session.apply_move(move_from_usi(token)))
            commands.append(session.availability().target.position_command)
            views.append(session.current)
        self.assertEqual(views[0].position, views[1].position)
        self.assertNotEqual(views[0].identity, views[1].identity)
        self.assertEqual(commands[1], commands[0] + " " + " ".join(cycle))
        self.assertEqual(session.record_history, tuple(map(move_from_usi, HISTORY[:16])))

        moves = standard_moves()
        orders = (moves, moves[-2:] + moves[:-2])
        sessions = [AnalysisSession(ReplaySession(prepare_replay(battle_capture(order)), 12)) for order in orders]
        self.assertEqual(sessions[0].current.position.board, sessions[1].current.position.board)
        self.assertNotEqual(sessions[0].availability().target.position_command, sessions[1].availability().target.position_command)

    def test_rebuild_rejects_inconsistent_or_illegal_record_prefix_without_hiding_good_prefix(self):
        replay = history_replay(1)
        bad_frames = list(replay.prepared.frames)
        bad_frames[1] = bad_frames[0]
        session = AnalysisSession(ReplaySession(replace(replay.prepared, frames=tuple(bad_frames)), 1))
        self.assertIsNone(session.availability().position_command)
        self.assertIn("一致しません", session.availability().reason)
        session.select_record_ply(0)
        self.assertEqual(session.availability().target.position_command, "position startpos")
        session.select_record_ply(2)
        self.assertIn("1手局面", session.availability().reason)

        old = old_replay(standard_document(moves="▲６四歩"))
        source = replace(old.prepared.source, record=replace(old.prepared.record, moves=(Move("6e", "6c"),)))
        changed = AnalysisSession(ReplaySession(replace(old.prepared, source=source), 1))
        self.assertIsNone(changed.availability().position_command)
        self.assertIn("合法に再現できません", changed.availability().reason)

    def test_mate_has_a_reproducible_position_but_no_search_target(self):
        total = len(MATE_HISTORY)
        session = AnalysisSession(history_replay(total, history=MATE_HISTORY, games_plies=total))
        self.assertFalse(session.current.has_legal_moves)
        self.assertTrue(session.current.position.to_position().is_checkmate())
        available = session.availability()
        self.assertIsNone(available.target)
        self.assertEqual(available.position_command, "position startpos moves " + " ".join(MATE_HISTORY))
        self.assertIn("合法手", available.reason)


class PVReplayTest(unittest.TestCase):
    def test_freezes_tokens_replays_legal_prefix_and_imports_across_phase_boundary(self):
        session = AnalysisSession(history_replay(10))
        original = session.current
        tokens = ["B*6f", "B*6a", "1e1d", "9a9b", "1a2c"]
        pv = prepare_pv_replay(context(session), tokens)
        tokens[0] = "R*6f"
        self.assertEqual(pv.tokens[0], "B*6f")
        self.assertEqual((pv.diagnostic.ply, len(pv.steps)), (4, 3))
        self.assertIn("USI着手が不正", pv.diagnostic.message)
        self.assertEqual(pv.position_at(0), original.position)
        self.assertEqual([pv.position_at(ply).phase for ply in range(4)], ["配置", "配置", "対局", "対局"])
        self.assertIs(session.current, original)
        self.assertTrue(session.import_pv(pv, 3))
        self.assertEqual(session.current.position, pv.position_at(3))
        self.assertEqual(session.availability().target.position_command,
                         "position startpos moves " + " ".join((*HISTORY[:10], "B*6f", "B*6a", "1e1d")))
        self.assertFalse(session.import_pv(pv, 1))

    def test_pv_illegal_special_truncated_and_import_is_atomic(self):
        session = AnalysisSession(history_replay(10))
        root = session.current
        pv = prepare_pv_replay(context(session), ("B*6f", "B*6a", "B*1f"))
        self.assertEqual((pv.diagnostic.ply, len(pv.steps)), (3, 2))
        self.assertIn("合法手", pv.diagnostic.message)
        altered = replace(pv, steps=(pv.steps[0], replace(pv.steps[1], position=root.position)))
        self.assertFalse(session.import_pv(altered, 2))
        self.assertIs(session.current, root)
        self.assertEqual(session.variation, ())
        self.assertFalse(session.import_pv(pv, 3))
        special = prepare_pv_replay(context(session), ("B*6f", "resign", "B*6a"))
        self.assertEqual((special.terminal, special.diagnostic.ply, len(special.steps)), ("resign", 3, 1))
        finite = prepare_pv_replay(context(session), ("B*6f",), truncated=True)
        self.assertEqual(finite.diagnostic.ply, 2)
        self.assertIsNone(prepare_pv_replay(context(session), ("B*6f",), cancelled=lambda: True))
