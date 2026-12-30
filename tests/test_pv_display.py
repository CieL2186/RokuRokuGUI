import json
from dataclasses import replace
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import Mock, patch

from source.engine.search_info import SearchContext, SearchEngine, SearchPosition
from source.engine.usi_parser import USIIdentity, move_from_usi
from source.gui.pv_conversion import PVConversion, PVRequest
from source.kifu.pv import format_principal_variation
from source.core.position import Position
from test_repetition import position_for


class PVDisplayTest(unittest.TestCase):
    def context(self, position, *, phase_ply=None):
        return SearchContext(1, SearchEngine(1, USIIdentity()), SearchPosition.capture(position),
                             len(position.move_history), phase_ply=phase_ply)

    def placement_root(self):
        moves = json.loads(Path("stage4-results/history.json").read_text(encoding="utf-8"))
        position = Position(keep_undo=False)
        for token in moves[:10]:
            self.assertTrue(position.do_move(move_from_usi(token)))
        return position

    def test_cancel_releases_completed_job_and_keeps_running_job_accounted_for(self):
        entered, release = Event(), Event()

        def formatter(*args, **kwargs):
            entered.set()
            release.wait(3)
            return format_principal_variation(*args, **kwargs)

        conversion = PVConversion("test-pv", formatter)
        self.addCleanup(conversion.shutdown)
        self.addCleanup(release.set)
        request = PVRequest(self.context(self.placement_root(), phase_ply=11), ("B*6f",), False)
        conversion.update({1: request})
        self.assertTrue(entered.wait(2))
        job = conversion._active
        conversion.cancel()
        self.assertTrue(conversion.busy)
        self.assertFalse(job.requests)
        release.set()
        self.assertEqual(job.future.result(3), {})
        self.assertFalse(conversion.busy)
        conversion.update({1: request})
        self.assertIn(1, conversion._active.future.result(3))
        conversion.cancel()
        self.assertIsNone(conversion._active)
        self.assertFalse(conversion._converted)

    def test_identical_pvs_share_notation_only_within_one_conversion(self):
        formatter = Mock(wraps=format_principal_variation)
        conversion = PVConversion("test-pv", formatter)
        self.addCleanup(conversion.shutdown)
        context = self.context(self.placement_root(), phase_ply=11)
        request = PVRequest(context, ("B*6f",), False)
        requests = {1: request, 2: replace(request), 3: replace(request, truncated=True),
                    4: replace(request, context=replace(context, search_id=2))}
        results = conversion._convert(requests, Event())
        self.assertEqual(set(results), set(requests))
        self.assertEqual(formatter.call_count, 3)
        self.assertEqual(results[1], results[2])
        self.assertIsNone(results[1].diagnostic)
        self.assertIn("保持上限", results[3].diagnostic)
        self.assertEqual(results[4], results[1])
        conversion._convert({1: request}, Event())
        self.assertEqual(formatter.call_count, 4)

    def test_repeated_positions_reuse_labels_but_keep_every_move_and_check_illegal_suffix(self):
        position = position_for({"6f": "K", "1a": "k", "4e": "G", "3b": "g"})
        context = self.context(position, phase_ply=2)
        cycle = ("4e4d", "3b3c", "4d4e", "3c3b")
        tokens = cycle * 64
        from source.kifu import pv as notation
        with patch.object(notation, "format_move", wraps=notation.format_move) as formatter:
            result = format_principal_variation(context, tokens, truncated=True)
        self.assertEqual(len(result.moves), 256)
        self.assertEqual(result.moves[:4], result.moves[-4:])
        self.assertLessEqual(formatter.call_count, 5)
        self.assertIn("保持上限", result.diagnostic)
        invalid = format_principal_variation(context, tokens + ("4e1a",))
        self.assertEqual(invalid.moves, result.moves)
        self.assertIn("257手目", invalid.diagnostic)
        self.assertEqual(context, self.context(position, phase_ply=2))

    def test_captured_real_pv_crosses_from_placement_into_battle(self):
        position = self.placement_root()
        context = self.context(position, phase_ply=11)
        pv = format_principal_variation(
            context, "B*6f B*6a 1e1d 1a2c 1f2d 6b6c 2d1b+".split(),
        )
        self.assertEqual(pv.placements, ("▲６六角", "△６一角"))
        self.assertEqual(pv.moves, ("▲１四歩", "△２三桂", "▲２四桂", "△６三歩", "▲１二桂成"))
        self.assertIsNone(pv.diagnostic)
        self.assertEqual(self.context(position, phase_ply=11), context)

    def test_rook_bishop_exclusion_and_illegal_suffix_keep_the_prefix(self):
        context = self.context(self.placement_root(), phase_ply=11)
        pv = format_principal_variation(context, ("R*6f", "B*6a", "B*1f"))
        self.assertEqual(pv.placements, ("▲６六飛", "△６一角"))
        self.assertEqual(pv.moves, ())
        self.assertIn("PV 3手目", pv.diagnostic)
        self.assertIn("B*1f", pv.diagnostic)

    def test_capture_same_square_promotion_and_declined_promotion(self):
        position = position_for({"6f": "K", "1a": "k", "3c": "P", "3b": "p"})
        position.move_history.append(move_from_usi("3a3b"))
        context = self.context(position, phase_ply=8)
        self.assertEqual(format_principal_variation(context, ("3c3b",)).moves, ("▲同歩不成",))
        self.assertEqual(format_principal_variation(context, ("3c3b+",)).moves, ("▲同歩成",))
        self.assertEqual(position.get_piece_at("3b"), "p")

    def test_drop_uses_existing_ki2_notation(self):
        position = position_for({"6f": "K", "1a": "k", "4e": "G"})
        position.hands["black"]["G"] = 1
        pv = format_principal_variation(self.context(position), ("G*3d",))
        self.assertEqual(pv.moves, ("▲３四金打",))
        self.assertEqual(position.hands["black"], {"G": 1})

    def test_special_malformed_truncated_and_cancelled_variations(self):
        context = self.context(Position(keep_undo=False))
        resign = format_principal_variation(context, ("N*1f", "resign", "K*1a"))
        self.assertEqual(resign.placements, ("▲１六桂", "投了"))
        self.assertIn("特殊応答", resign.diagnostic)
        bad = format_principal_variation(context, ("N*1f", "9a9b"))
        self.assertEqual(bad.placements, ("▲１六桂",))
        self.assertIn("USI着手が不正", bad.diagnostic)
        self.assertIn("保持上限", format_principal_variation(context, ("N*1f",), truncated=True).diagnostic)
        self.assertIsNone(format_principal_variation(context, ("N*1f",), cancelled=lambda: True))
