from contextlib import redirect_stdout
from dataclasses import FrozenInstanceError
from io import StringIO
import unittest

from source.core.position import Position
from source.engine.search_info import (
    CentipawnScore, CompleteInfoBuffer, MateScore, SearchContext, SearchEngine, SearchInfoAccumulator, SearchPosition,
    normalize_score,
)
from source.engine.usi_parser import (
    MAX_PV_MOVES, MAX_SEARCH_CANDIDATES, MAX_SEARCH_INFO_BYTES, RawSearchScore, ResponseKind, ScoreBound,
    ScoreKind, SearchProgress, USIIdentity, USIParser, WinDrawLoss, move_from_usi,
)


# Captured in stage 1 from YaneuraOu NNUE 6.00 64AVX2BMI2 EVAL_LEARN
# (binary a17890e39d301dde..., eval ff77c07a3fe7725a...). The placement and
# bound samples use history.json, and the mate samples use nnue-mate-history.json.
PLACEMENT = (
    "info depth 6 seldepth 6 score cp 141 nodes 319 nps 319000 time 1 "
    "pv B*6f B*6a 1e1d 1a2c 1f2d 6b6c 2d1b+"
)
WHITE_PLACEMENT = (
    "info depth 6 seldepth 6 score cp -135 nodes 359 nps 359000 time 1 "
    "pv R*6a 1e1d 1a2c 1f2d 6b6c 2d1b+"
)
WHITE_BATTLE = "info depth 3 seldepth 3 score cp 151 nodes 80 nps 80000 time 1 pv 1b1c 3e3d 2b2c"
WHITE_LOWER = (
    "info depth 13 seldepth 19 score cp 113 lowerbound nodes 1887148 nps 541972 "
    "hashfull 415 time 3482 pv 5b5c"
)
WHITE_UPPER = (
    "info depth 13 seldepth 19 score cp 14 upperbound nodes 1635368 nps 542230 "
    "hashfull 367 time 3016 pv 5b5c 5e5d"
)
WHITE_MATE = "info depth 6 seldepth 4 score mate 3 nodes 451 nps 225500 time 2 pv R*3f 4f3f 3d3e+"
BLACK_MATED = "info depth 6 seldepth 3 score mate -2 nodes 13 nps 6500 time 2 pv 4f3f 3d3e+"
MATE_MINUS_ZERO = "info depth 0 seldepth 0 score mate -0 nodes 0 nps 0 time 1 pv resign"
MULTIPV_ONE = "info depth 4 seldepth 4 score cp 142 multipv 1 nodes 81 nps 81000 time 1 pv B*6f B*6a 1e1d 1a2c"
MULTIPV_TWO = "info depth 4 seldepth 4 score cp -135 multipv 2 nodes 81 nps 81000 time 1 pv R*6f B*6a 1e1d 2b2c"
MULTIPV_THREE = "info depth 1 seldepth 1 score cp 130 multipv 3 nodes 28 nps 14000 time 2 pv 1b1c"


class SearchInfoTest(unittest.TestCase):
    def info(self, line):
        response = USIParser.parse(line)
        self.assertIs(response.kind, ResponseKind.INFO)
        parsed = USIParser.parse_info(response.text)
        self.assertIsNotNone(parsed, line)
        return parsed

    def context(self, side="black", search_id=1):
        position = Position(keep_undo=False)
        if side == "white":
            with redirect_stdout(StringIO()):
                self.assertTrue(position.do_move(move_from_usi("K*6f")))
        return SearchContext(search_id, SearchEngine(7, USIIdentity(name="NNUE")),
                             SearchPosition.capture(position), len(position.move_history))

    def test_repeated_long_tail_is_validated_per_rank_and_never_hides_malformed_rows(self):
        buffer = CompleteInfoBuffer()
        tail = " 1e1d 1a2c" * 100
        first = "depth 8 score cp 50 multipv 1 nodes 100 pv B*6f" + tail
        self.assertTrue(buffer.offer(first))
        self.assertFalse(buffer.offer(first + " bad"))
        self.assertFalse(buffer.offer(first + " "))
        self.assertFalse(buffer.offer(first + " rrwdl"))
        self.assertFalse(buffer.offer(first.replace("B*6f", "R*6f"), accepts_first_move=lambda t: False))
        self.assertEqual(buffer.take(), (first,))
        second = first.replace("cp 50", "cp -30").replace("nodes 100", "nodes 200")
        self.assertTrue(buffer.offer(second))
        self.assertEqual(buffer.take(), (second,))
        self.assertFalse(buffer.offer(second.replace("multipv 1", "multipv 99")))

    def test_real_placement_pv_and_all_progress_fields(self):
        info = self.info(PLACEMENT)
        self.assertEqual(info.raw_text, PLACEMENT.removeprefix("info "))
        self.assertEqual(info.rank, 1)
        self.assertEqual(info.progress, SearchProgress(depth=6, seldepth=6, nodes=319, nps=319000, time_ms=1))
        self.assertEqual(info.score, RawSearchScore(ScoreKind.CP, "141"))
        self.assertEqual(info.pv, ("B*6f", "B*6a", "1e1d", "1a2c", "1f2d", "6b6c", "2d1b+"))

    def test_real_cp_sign_for_both_phases(self):
        for label, line, side, expected in (
            ("black placement", PLACEMENT, "black", 141),
            ("white placement", WHITE_PLACEMENT, "white", 135),
            ("white battle", WHITE_BATTLE, "white", -151),
        ):
            with self.subTest(label=label):
                info = self.info(line)
                self.assertEqual(normalize_score(info.score, side), CentipawnScore(expected, ScoreBound.EXACT))

    def test_real_lower_and_upper_bounds_reverse_for_white(self):
        for line, raw_bound, reversed_bound, value, hashfull in (
            (WHITE_LOWER, ScoreBound.LOWER, ScoreBound.UPPER, 113, 415),
            (WHITE_UPPER, ScoreBound.UPPER, ScoreBound.LOWER, 14, 367),
        ):
            with self.subTest(bound=raw_bound):
                info = self.info(line)
                self.assertEqual(info.score, RawSearchScore(ScoreKind.CP, str(value), raw_bound))
                self.assertEqual(info.progress.hashfull, hashfull)
                self.assertEqual(normalize_score(info.score, "white"), CentipawnScore(-value, reversed_bound))
                self.assertEqual(normalize_score(info.score, "black"), CentipawnScore(value, raw_bound))

    def test_real_mate_in_plies_preserves_winner(self):
        for line, side, plies in ((WHITE_MATE, "white", 3), (BLACK_MATED, "black", 2)):
            with self.subTest(side=side):
                self.assertEqual(normalize_score(self.info(line).score, side), MateScore("white", plies, ScoreBound.EXACT))

    def test_real_mate_minus_zero_preserves_the_negative_sign(self):
        info = self.info(MATE_MINUS_ZERO)
        self.assertEqual(info.progress.depth, 0)
        self.assertEqual(info.progress.nodes, 0)
        self.assertEqual(info.pv, ("resign",))
        self.assertEqual(info.score.token, "-0")
        self.assertEqual(normalize_score(info.score, "black"), MateScore("white", 0, ScoreBound.EXACT))
        self.assertEqual(normalize_score(info.score, "white"), MateScore("black", 0, ScoreBound.EXACT))

    def test_mate_without_distance_and_bounds(self):
        wins = self.info("info score mate + lowerbound").score
        loses = self.info("info score mate - upperbound").score
        unsigned_zero = self.info("info score mate 0").score
        self.assertEqual(normalize_score(wins, "white"), MateScore("white", None, ScoreBound.UPPER))
        self.assertEqual(normalize_score(loses, "white"), MateScore("black", None, ScoreBound.LOWER))
        self.assertEqual(normalize_score(unsigned_zero, "black"), MateScore(None, 0, ScoreBound.EXACT))

    def test_zero_no_score_and_explicit_score_none_are_distinct(self):
        self.assertIsNone(self.info("info nodes 10").score)
        missing = self.info("info score none").score
        zero = self.info("info score cp +0").score
        self.assertIs(missing.kind, ScoreKind.NONE)
        self.assertIsNone(normalize_score(missing, "white"))
        self.assertEqual(zero.token, "+0")
        self.assertEqual(normalize_score(zero, "white"), CentipawnScore(0, ScoreBound.EXACT))

    def test_real_multipv_samples_keep_their_rank_and_root_move(self):
        tracker = SearchInfoAccumulator(self.context())
        # Row order is not a rank signal. Samples here come from two actual positions.
        for line in (MULTIPV_TWO, MULTIPV_ONE):
            tracker.update(self.info(line))
        first, second = tracker.snapshot().candidates
        self.assertEqual((first.rank, second.rank), (1, 2))
        self.assertEqual(first.latest_pair.info.pv[0], "B*6f")
        self.assertEqual(second.latest_pair.info.pv[0], "R*6f")
        self.assertEqual(second.latest_pair.black_score.value, -135)
        third = self.info(MULTIPV_THREE)
        self.assertEqual((third.rank, third.pv), (3, ("1b1c",)))

    def test_wdl_is_parsed_with_its_score_rank_depth_and_pv(self):
        line = MULTIPV_TWO.replace(" pv ", " rrwdl v1 V2-calibration_0.1 placement 580 130 290 pv ")
        info = self.info(line)
        self.assertEqual(info.wdl, WinDrawLoss("v1", "V2-calibration_0.1", "placement", 580, 130, 290))
        self.assertEqual((info.rank, info.progress, info.score, info.pv),
                         (2, self.info(MULTIPV_TWO).progress, RawSearchScore(ScoreKind.CP, "-135"),
                          ("R*6f", "B*6a", "1e1d", "2b2c")))
        self.assertFalse(info.wdl.is_decisive)

    def test_wdl_model_identifier_may_be_a_keyword_or_use_all_64_characters(self):
        for model in ("pv", "rrwdl", "multipv", "a" * 64):
            with self.subTest(model=model):
                info = self.info(f"info rrwdl v1 {model} match 0 1000 0 pv 1b1c")
                self.assertEqual(info.wdl, WinDrawLoss("v1", model, "match", 0, 1000, 0))
                self.assertEqual(info.pv, ("1b1c",))
        decisive = self.info("info score mate -0 rrwdl v1 decisive-v1 match 0 0 1000 pv resign").wdl
        self.assertTrue(decisive.is_decisive)

    def test_bad_wdl_preserves_unambiguous_standard_fields(self):
        for field in (
            "rrwdl v2 future placement 580 130 290", "rrwdl v1 model future 580 130 290",
            "rrwdl v1 bad/id placement 580 130 290", "rrwdl v1 勝率 placement 580 130 290",
            f"rrwdl v1 {'x' * 65} placement 580 130 290", "rrwdl v1 model placement -1 1 1000",
            "rrwdl v1 model placement 1001 0 0", "rrwdl v1 model placement 580 130 291",
            "rrwdl v1 model placement ５８０ 130 290", "rrwdl v1 model placement 580 130",
            "rrwdl v1 pv placement 580 130", "rrwdl v1 pv invalid-phase 580 130 290",
            "rrwdl v1 model placement 580 130 290 0",
            "rrwdl v1 model placement " + "9" * 5000 + " 0 0",
            "rrwdl v1 x placement 580 130 290 rrwdl v1 y placement 130 580 290",
        ):
            with self.subTest(field=field[:100]):
                info = self.info(f"info depth 6 score cp 141 multipv 2 {field} pv R*6f B*6a")
                self.assertIsNone(info.wdl)
                self.assertEqual((info.rank, info.progress.depth, info.score.token, info.pv),
                                 (2, 6, "141", ("R*6f", "B*6a")))
        self.assertIsNone(USIParser.parse_info("rrwdl v9 missing multipv invalid score cp 141 pv R*6f"))

    def test_wdl_requires_a_nonempty_pv_immediately_after_its_fields(self):
        field = "rrwdl v1 model placement 580 130 290"
        for body, expected_pv in (
            (field, None), (field + " pv", ()), (field + " nodes 3 pv R*6f", ("R*6f",)),
            ("pv R*6f " + field, ("R*6f",)),
        ):
            with self.subTest(body=body):
                info = self.info("info score cp 12 " + body)
                self.assertEqual(info.score.token, "12")
                self.assertEqual(info.pv, expected_pv)
                self.assertIsNone(info.wdl)
        self.assertIsNone(USIParser.parse_info(f"score cp 12 pv R*6f {field} multipv 2"))
        self.assertEqual(self.info(f"info string {field} pv R*6f").message, f"{field} pv R*6f")

    def test_wdl_uses_the_immutable_root_side_and_requires_negotiation_and_matching_phase(self):
        line = self.info("info depth 4 score cp 20 rrwdl v1 model placement 640 110 250 pv K*6a")
        for side, expected in (("black", (640, 110, 250)), ("white", (250, 110, 640))):
            with self.subTest(side=side):
                context = self.context(side, search_id=3)
                tracker = SearchInfoAccumulator(context, wdl_enabled=True)
                tracker.update(line)
                snapshot = tracker.snapshot()
                candidate, = snapshot.candidates
                self.assertIs(candidate.latest_wdl, candidate.latest_pair)
                self.assertIs(candidate.latest_wdl.info, line)
                self.assertEqual(candidate.latest_wdl.black_wdl, WinDrawLoss("v1", "model", "placement", *expected))
                self.assertEqual(snapshot.context.engine.generation, 7)
                self.assertEqual(snapshot.context.search_id, 3)
                self.assertEqual(snapshot.context.position.side_to_move, side)
        unnegotiated = SearchInfoAccumulator(self.context())
        unnegotiated.update(line)
        mismatch = SearchInfoAccumulator(self.context(), wdl_enabled=True)
        mismatch.update(self.info("info depth 4 score cp 20 rrwdl v1 model match 640 110 250 pv K*6f"))
        for tracker in (unnegotiated, mismatch):
            snapshot = tracker.snapshot()
            self.assertIsNone(snapshot.latest_progress_info.wdl)
            self.assertIsNone(snapshot.candidates[0].latest_wdl)
            self.assertIsNone(snapshot.candidates[0].latest_pair.info.wdl)
            self.assertEqual(snapshot.candidates[0].latest_pair.black_score.value, 20)

    def test_candidate_wdl_expires_on_later_candidate_rows_and_survives_progress_only(self):
        tracker = SearchInfoAccumulator(self.context(), wdl_enabled=True)
        for rank, move in ((1, "B*6f"), (2, "R*6f")):
            tracker.update(self.info(f"info depth 4 multipv {rank} score cp 20 "
                                     f"rrwdl v1 model placement 640 110 250 pv {move}"))
        first, second = tracker.snapshot().candidates
        tracker.update(self.info("info depth 5 nodes 300"))
        self.assertEqual(tracker.snapshot().candidates, (first, second))
        tracker.update(self.info("info depth 4 multipv 1 pv N*6f"))
        replaced, unaffected = tracker.snapshot().candidates
        self.assertEqual(replaced.latest_pv.info.pv, ("N*6f",))
        self.assertIs(replaced.latest_pair, first.latest_pair)
        self.assertIsNone(replaced.latest_wdl)
        self.assertIs(unaffected, second)
        tracker.update(self.info("info depth 5 multipv 1 rrwdl v1 second-model placement 500 150 350 pv N*6f"))
        updated = tracker.snapshot().candidates[0]
        self.assertIs(updated.latest_wdl, updated.latest_pv)
        self.assertEqual(updated.latest_wdl.black_wdl.model_id, "second-model")
        self.assertIsNone(updated.latest_wdl.black_score)
        tracker.update(self.info("info depth 6 multipv 1 score cp 30"))
        self.assertIsNone(tracker.snapshot().candidates[0].latest_wdl)

    def test_partial_score_and_pv_never_make_a_pair(self):
        tracker = SearchInfoAccumulator(self.context())
        tracker.update(self.info(PLACEMENT))
        previous = tracker.snapshot()
        for line in ("info depth 7 score cp 150", "info depth 8 pv B*6f", "info depth 8 pv R*6f invalid"):
            tracker.update(self.info(line))
        rank, = tracker.snapshot().candidates
        self.assertEqual(rank.latest_score.info.progress.depth, 7)
        self.assertEqual(rank.latest_pv.info.progress.depth, 8)
        self.assertEqual(rank.latest_pv.info.pv, ("R*6f", "invalid"))
        self.assertIs(rank.latest_pair, previous.candidates[0].latest_pair)
        self.assertLess(rank.latest_score.sequence, rank.latest_pv.sequence)

    def test_partial_rows_at_same_depth_and_different_ranks_stay_separate(self):
        tracker = SearchInfoAccumulator(self.context())
        for line in ("info depth 2 multipv 2 score cp -80", "info depth 2 pv B*6f", "info depth 2 score cp 10"):
            self.assertTrue(tracker.update(self.info(line)))
        first, second = tracker.snapshot().candidates
        self.assertIsNone(first.latest_pair)
        self.assertIsNone(second.latest_pair)
        self.assertIsNone(second.latest_pv)
        self.assertEqual(first.latest_pv.info.pv, ("B*6f",))
        self.assertEqual(second.latest_score.black_score.value, -80)

    def test_empty_pv_and_score_none_do_not_overwrite_the_last_pair(self):
        tracker = SearchInfoAccumulator(self.context())
        tracker.update(self.info(PLACEMENT))
        tracker.update(self.info("info depth 8 score none pv"))
        rank, = tracker.snapshot().candidates
        self.assertEqual(rank.latest_score.info.score.kind, ScoreKind.NONE)
        self.assertIsNone(rank.latest_score.black_score)
        self.assertEqual(rank.latest_pv.info.pv, ())
        self.assertEqual(rank.latest_pair.info.progress.depth, 6)

    def test_partial_progress_does_not_relabel_previous_score_and_pv(self):
        tracker = SearchInfoAccumulator(self.context())
        tracker.update(self.info(PLACEMENT))
        tracker.update(self.info("info nodes 400 currmove B*6f currmovenumber 2"))
        tracker.update(self.info("info depth 9"))
        tracker.update(self.info("info depth 7 seldepth 8 multipv 2 nodes 500 time 3"))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot.progress, SearchProgress(depth=9, nodes=500, nps=319000, time_ms=3,
                                                           currmove="B*6f", currmovenumber=2))
        self.assertEqual(snapshot.candidates[0].latest_pair.info.progress.depth, 6)

    def test_malformed_numeric_fields_allow_other_unambiguous_fields(self):
        info = self.info("info depth seldepth nope score cp invalid nodes 23 nps -1 time 0")
        self.assertIsNone(info.score)
        self.assertEqual(info.progress, SearchProgress(nodes=23, time_ms=0))
        self.assertEqual(self.info("info score mate nodes 3").progress.nodes, 3)

    def test_ambiguous_input_is_rejected(self):
        for body in (
            "", "depth 1\nnodes 2", "depth 1\rnodes 2", "depth 1 depth 2",
            "score cp 30 upperbound lowerbound", "multipv score cp 30", "multipv -1 score cp 30",
            "multipv 0 score cp 30", "multipv invalid score cp 30", "multipv 1 multipv 2 pv 1e1d",
            "score cp 30 pv 1e1d multipv 2",
            "bestmove 1e1d", "unknown_extension score cp 30", "score cp 30 unknown_extension pv 1e1d",
        ):
            with self.subTest(body=body):
                self.assertIsNone(USIParser.parse_info(body))

    def test_string_refutation_and_currline_own_their_tail(self):
        for field in ("string", "refutation", "currline"):
            with self.subTest(field=field):
                info = self.info("info depth 2 " + field + " score cp 91 multipv 2 pv K*1a")
                self.assertEqual(info.progress.depth, 2)
                self.assertEqual(info.rank, 1)
                self.assertIsNone(info.score)
                self.assertIsNone(info.pv)
        diagnostic = self.info("info string read book file : book/standard_book.db")
        self.assertEqual(diagnostic.message, "read book file : book/standard_book.db")
        self.assertFalse(SearchInfoAccumulator(self.context()).update(diagnostic))

    def test_progress_supports_large_counters_without_unbounded_integer_conversion(self):
        info = self.info("info nodes 9223372036854775807 nps 9223372036854775808 time " + "9" * 5000)
        self.assertEqual(info.progress.nodes, 9223372036854775807)
        self.assertIsNone(info.progress.nps)
        self.assertIsNone(info.progress.time_ms)
        self.assertIsNone(self.info("info score cp １２３").score)

    def test_input_size_is_bounded_in_utf8_bytes(self):
        header = "string "
        limit = MAX_SEARCH_INFO_BYTES - len(header)
        self.assertIsNotNone(USIParser.parse_info(header + "a" * limit))
        self.assertIsNone(USIParser.parse_info(header + "a" * (limit + 1)))
        self.assertIsNotNone(USIParser.parse_info(header + "駒" * (limit // 3)))
        self.assertIsNone(USIParser.parse_info(header + "駒" * (limit // 3 + 1)))

    def test_pv_token_count_is_bounded_and_raw_text_is_available(self):
        body = "pv " + " ".join(["B*6f"] * MAX_PV_MOVES + ["7z7z"])
        info = USIParser.parse_info(body)
        self.assertEqual(len(info.pv), MAX_PV_MOVES)
        self.assertEqual(info.raw_text, body)
        self.assertTrue(info.pv_truncated)
        self.assertFalse(self.info("info pv B*6f 7z7z").pv_truncated)

    def test_candidate_slots_do_not_grow_with_info_count(self):
        tracker = SearchInfoAccumulator(self.context())
        for update in range(200):
            for rank in range(1, MAX_SEARCH_CANDIDATES + 1):
                prefix = f"depth {update} multipv {rank}"
                for suffix in ("score cp 11 pv B*6f", "score cp 12", "pv R*6f"):
                    tracker.update(USIParser.parse_info(f"{prefix} {suffix}"))
        self.assertIsNone(USIParser.parse_info(f"multipv {MAX_SEARCH_CANDIDATES + 1} score cp 30"))
        snapshot = tracker.snapshot()
        self.assertEqual(len(snapshot.candidates), MAX_SEARCH_CANDIDATES)
        for result in snapshot.candidates:
            self.assertEqual(result.latest_pair.info.pv, ("B*6f",))
            self.assertEqual(result.latest_score.black_score.value, 12)
            self.assertEqual(result.latest_pv.info.pv, ("R*6f",))
            self.assertEqual(result.latest_score.info.progress.depth, 199)

    def test_search_position_and_snapshots_are_detached(self):
        with redirect_stdout(StringIO()):
            position = Position()
            self.assertTrue(position.do_move(move_from_usi("B*6f")))
            root = SearchPosition.capture(position)
            self.assertTrue(position.undo_move())
        context = SearchContext(5, SearchEngine(2, USIIdentity(name="NNUE")), root, 1, phase_ply=2,
                                series_id=1, match_id=2, turn_id=3, revision=4, undo_generation=0)
        self.assertEqual(root.side_to_move, "white")
        self.assertEqual(root.phase, "配置")
        self.assertEqual(root.previous_move.to_usi(), "B*6f")
        self.assertEqual(dict(root.board)["6f"], "B")
        self.assertNotIn("R", dict(root.black_hand))
        self.assertIsNone(position.board["6f"])
        self.assertEqual(context.target_ply, 2)
        tracker = SearchInfoAccumulator(context)
        old = tracker.snapshot()
        tracker.update(self.info(WHITE_PLACEMENT))
        new = tracker.snapshot()
        self.assertEqual(old.candidates, ())
        self.assertEqual(new.candidates[0].latest_pair.black_score.value, 135)
        self.assertIs(new.context, context)
        with self.assertRaises(FrozenInstanceError):
            root.side_to_move = "black"
        self.assertEqual(SearchInfoAccumulator(self.context(search_id=6)).snapshot().candidates, ())
