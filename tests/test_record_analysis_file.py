from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from source.engine.analysis_files import AnalysisFiles, EvaluationFiles, analysis_digest
from source.engine.search_info import CentipawnScore, MateScore
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.usi_parser import ScoreBound, SearchProgress, USIIdentity, USIParser
from source.kifu.file_identity import inspect_target
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, PlacementOutputFormat, save_ki2
from source.kifu.placement_file import load_placement_file
from source.kifu.record_analysis import PositionAnalysis, PositionAnalysisStatus, PositionCandidate, RecordAnalysis, RecordEngineProfile
from source.kifu.record_analysis_file import RecordAnalysisArchive, RecordAnalysisFileError, load_record_analysis, save_record_analysis
from source.kifu.replay import ReplayCancelled, prepare_replay
from test_analysis_session import history_replay, old_replay
from test_ki2_reader import standard_document
from test_placement_files import battle_capture, placement_capture
from test_record_analysis import between


def engine_profile():
    files = AnalysisFiles("nnue.exe", "a" * 64, "b" * 64, "c" * 64, EvaluationFiles("file", "nn.bin", "d" * 64))
    return RecordEngineProfile("nnue.exe", USIIdentity("検証エンジン", "作者", "1.0"), 3, files)


def settled(analysis, ply, score):
    progress = SearchProgress(depth=13, seldepth=17, nodes=400, nps=12345, time_ms=57, hashfull=35,
                              currmove=analysis.actual_move(ply).to_usi())
    move = progress.currmove
    reply = USIParser.parse_bestmove(move)
    candidate = PositionCandidate(1, score, progress, move, False)
    status = PositionAnalysisStatus.NO_SCORE if score is None else PositionAnalysisStatus.COMPLETE
    return PositionAnalysis(status, score, 13, reply, (candidate,), progress=progress,
                            score_pv_first=move if score is not None else None)


class RecordAnalysisFileTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="roku-record-file-")))
        self.path = self.root / "result.analysis.json"

    def test_utf8_round_trip_for_v2_rrkifu_and_old_preserves_values_and_states(self):
        full = history_replay(games_plies=16)
        ki2 = self.root / "current.ki2"
        save_ki2(Ki2SavePlan(full.prepared.source, ki2, Ki2OutputFormat.ENRICHED))
        partial = self.root / "partial.rrkifu"
        save_ki2(Ki2SavePlan(placement_capture(full.prepared.record.placement.moves[:3]), partial, PlacementOutputFormat.JSON))
        legacy = self.root / "old.ki2"
        legacy.write_bytes(standard_document(moves="▲６四歩 △１三歩 ▲５四歩 △２三歩").encode("cp932"))
        for source, loader in ((ki2, load_ki2), (partial, load_placement_file), (legacy, load_ki2)):
            with self.subTest(source=source.name):
                original = source.read_bytes()
                prepared = prepare_replay(loader(source))
                for complete in (False, True):
                    model = RecordAnalysis(prepared, between(0, 3), AnalysisSearchSettings(AnalysisSearchMode.NODES, 100))
                    model.store_result(0, settled(model, 0, CentipawnScore(-6150, ScoreBound.UPPER)))
                    model.store_result(1, settled(model, 1, MateScore("black", None, ScoreBound.LOWER)))
                    if complete:
                        model.store_result(2, settled(model, 2, None))
                        model.store_result(3, PositionAnalysis(PositionAnalysisStatus.UNAVAILABLE, reason="合法手なし"))
                    else:
                        model.store_result(3, PositionAnalysis(PositionAnalysisStatus.FAILED, reason="応答なし"))
                    save_record_analysis(self.path, RecordAnalysisArchive(model, engine_profile()), inspect_target(self.path))
                    self.assertIn("検証エンジン", self.path.read_bytes().decode("utf-8"))
                    loaded = load_record_analysis(self.path, prepare_replay(loader(source)))
                    self.assertEqual(loaded.engine, engine_profile())
                    self.assertEqual(loaded.analysis.settings, model.settings)
                    self.assertEqual(loaded.positions, model.saved_results())
                    for ply in range(prepared.total_plies + 1):
                        self.assertEqual(loaded.analysis.result(ply), model.result(ply))
                self.assertEqual(source.read_bytes(), original)

    def test_record_identity_checks_start_placement_order_and_recorded_moves(self):
        model = RecordAnalysis(history_replay(games_plies=13).prepared)
        save_record_analysis(self.path, RecordAnalysisArchive(model, engine_profile()), None)
        other_order = list(history_replay(games_plies=13).prepared.record.placement.moves)
        other_order[:2], other_order[2:4] = other_order[2:4], other_order[:2]
        # Use a completed placement with the same board and a different sequence of turns.
        alternate = prepare_replay(battle_capture(tuple(other_order), advance=True))
        self.assertEqual(alternate.frames[12], model.prepared.frames[12])
        self.assertEqual(alternate.record.moves, model.prepared.record.moves)
        different = history_replay(games_plies=14).prepared
        old = old_replay(standard_document(moves="▲６四歩")).prepared
        for replay in (alternate, different, old):
            with self.subTest(replay=replay), self.assertRaisesRegex(RecordAnalysisFileError, "一致しません"):
                load_record_analysis(self.path, replay)

    def test_corrupt_duplicate_unknown_and_oversize_are_rejected(self):
        model = RecordAnalysis(history_replay().prepared)
        model.store_result(0, settled(model, 0, CentipawnScore(10, ScoreBound.EXACT)))
        save_record_analysis(self.path, RecordAnalysisArchive(model, engine_profile()), None)
        original = self.path.read_bytes()
        document = json.loads(original)
        document["version"] = 2
        self.path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(RecordAnalysisFileError, "バージョン"):
            load_record_analysis(self.path, model.prepared)
        document["version"] = 1
        document["analysis"]["positions"][0]["score"]["value"] = 40
        self.path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(RecordAnalysisFileError, "破損"):
            load_record_analysis(self.path, model.prepared)
        document["analysis"]["positions"].append(document["analysis"]["positions"][0])
        document["sha256"] = analysis_digest(document["analysis"])
        self.path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(RecordAnalysisFileError, "重複"):
            load_record_analysis(self.path, model.prepared)
        for broken in (b"{ not json", b'{"x": 1, "x": 2}', b'\xff', b"[" * 2000):
            self.path.write_bytes(broken)
            with self.assertRaises(RecordAnalysisFileError):
                load_record_analysis(self.path, model.prepared)
        self.path.write_bytes(original)
        with patch("source.kifu.record_analysis_file.MAX_ARCHIVE_BYTES", 64):
            with self.assertRaisesRegex(RecordAnalysisFileError, "大きすぎ"):
                load_record_analysis(self.path, model.prepared)

    def test_atomic_save_cancel_failure_and_destination_change_preserve_existing_bytes(self):
        model = RecordAnalysis(history_replay().prepared)
        archive = RecordAnalysisArchive(model, engine_profile())
        self.path.write_bytes(b"previous")
        expected = inspect_target(self.path)
        cancelled = Event()
        fsync = os.fsync

        def cancel_after_write(descriptor):
            fsync(descriptor)
            cancelled.set()

        with patch("source.kifu.record_analysis_file.os.fsync", side_effect=cancel_after_write):
            with self.assertRaises(ReplayCancelled):
                save_record_analysis(self.path, archive, expected, cancelled)
        self.assertEqual(self.path.read_bytes(), b"previous")
        with patch("source.kifu.record_analysis_file.os.replace", side_effect=OSError("publication failed")):
            with self.assertRaises(RecordAnalysisFileError):
                save_record_analysis(self.path, archive, expected)
        self.assertEqual(self.path.read_bytes(), b"previous")
        with patch("source.kifu.record_analysis_file.MAX_ARCHIVE_BYTES", 64):
            with self.assertRaises(RecordAnalysisFileError):
                save_record_analysis(self.path, archive, expected)
        self.assertEqual(self.path.read_bytes(), b"previous")
        self.path.write_bytes(b"another file")
        with self.assertRaisesRegex(RecordAnalysisFileError, "変更"):
            save_record_analysis(self.path, archive, expected)
        self.assertEqual(self.path.read_bytes(), b"another file")
        self.assertEqual(list(self.root.glob(".roku-analysis-*.tmp")), [])

    def test_even_a_json_alias_cannot_overwrite_the_original_record(self):
        path = self.root / "original.ki2"
        save_ki2(Ki2SavePlan(history_replay().prepared.source, path, Ki2OutputFormat.ENRICHED))
        contents = path.read_bytes()
        os.link(path, self.path)
        archive = RecordAnalysisArchive(RecordAnalysis(prepare_replay(load_ki2(path))), engine_profile())
        with self.assertRaisesRegex(RecordAnalysisFileError, "元の棋譜"):
            save_record_analysis(self.path, archive, inspect_target(self.path))
        self.assertEqual(path.read_bytes(), contents)
        self.assertEqual(self.path.read_bytes(), contents)

    def test_archive_stays_an_immutable_snapshot_when_results_advance(self):
        model = RecordAnalysis(history_replay().prepared)
        earlier = RecordAnalysisArchive(model, engine_profile())
        model.store_result(0, settled(model, 0, CentipawnScore(10, ScoreBound.EXACT)))
        save_record_analysis(self.path, earlier, None)
        loaded = load_record_analysis(self.path, model.prepared)
        self.assertEqual(earlier.revision, 0)
        self.assertEqual(loaded.positions, ())
