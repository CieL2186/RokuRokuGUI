from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from experimental_wdl_support import mock_experimental_manifest
from fixtures.experimental_wdl_engine import ALLOW, MODEL_ID, SHOW
from qt_test_support import destroy_widgets, show_before_engine_start, wait_for_qt
from source.controller.end_settings import Adjudication, EndSettings
from source.controller.game_controller import AIPlayer
from source.controller.match_controller import EndReason, GameState, MatchController
from source.controller.rematch import RematchRequest
from source.engine.ai_worker import AIWorker
from source.engine.experimental_wdl import ReferenceWDLPreset, load_experimental_manifest
from source.engine.search_info import SearchInfoAccumulator
from source.engine.search_limits import SearchMode, SearchSettings, effective_search_settings
from source.engine.usi_parser import USIParser, WDLKind, move_from_usi
from source.gui.kifu_dialogs import SaveChoice
from source.gui.kifu_save_worker import save_autosave
from source.gui.main_window import MainWindow
from source.gui.replay_panel import detail_text
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from source.kifu.model import RecordedEndReason
from source.kifu.placement_file import load_placement_file
from test_ai_move_pacing import ManualTimer
from test_analysis_gui import analysis_palette
from test_analysis_session import context, history_replay
from source.kifu.analysis_session import AnalysisSession


def matching_settings():
    return {
        "black_player": "AI", "white_player": "AI", "show_game_result": False,
        "black_engine_path": sys._base_executable, "white_engine_path": sys._base_executable,
        "black_search_settings": SearchSettings(SearchMode.NODES, 12_000),
        "white_search_settings": SearchSettings(SearchMode.NODES, 12_000), "time_mode": "none",
    }


def reference_manifest(path, *, censor_at=800):
    manifest = load_experimental_manifest(path)
    preset = ReferenceWDLPreset(mock_history()[:4], (), (), (), 12_000, 50_000, censor_at)
    return replace(manifest, reference=preset)


def mock_history():
    history_file = Path(__file__).resolve().parents[1] / "stage4-results" / "nnue-mate-history.json"
    return tuple(map(move_from_usi, json.loads(history_file.read_text(encoding="utf-8"))))


class ExperimentalWDLTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="roku-experimental-wdl-")))
        self.path, _, _ = mock_experimental_manifest(self.root)

    def test_manifest_conditions_are_checked_without_changing_the_requested_settings(self):
        manifest = load_experimental_manifest(self.path)
        settings = matching_settings()
        self.assertEqual(manifest.match_problem(settings, EndSettings()), "")
        for changed, label in (
            ({"black_player": "Human"}, "AI同士"),
            ({"time_mode": "byoyomi"}, "時間制限なし"),
            ({"start_position_mode": "current"}, "標準局面"),
            ({"black_search_settings": SearchSettings(SearchMode.NODES, 1)}, "12,000"),
            ({"continuous_enabled": True}, "連続対局"),
        ):
            with self.subTest(settings=changed):
                self.assertIn(label, manifest.match_problem(settings | changed, EndSettings()))
        self.assertIn("分けられません", replace(manifest, continuation_nodes=40000).match_problem(settings, EndSettings()))
        data = json.loads(self.path.read_bytes())
        data["placement"]["first_move"] = 4
        self.path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "配置フェーズ"):
            load_experimental_manifest(self.path)

    def test_experimental_wdl_requires_completed_in_scope_pv1(self):
        manifest = load_experimental_manifest(self.path)
        for ply, phase, rank, nodes, matches, entitled in (
            (4, "placement", 1, 12000, True, True),
            (11, "placement", 1, 12000, True, True),
            (3, "placement", 1, 12000, True, False),
            (12, "match", 1, 12000, True, False),
            (4, "placement", 2, 12000, True, False),
            (4, "placement", 1, 11999, True, False),
            (4, "placement", 1, 12000, False, False),
        ):
            with self.subTest(ply=ply, rank=rank, nodes=nodes, matches=matches):
                root = context(AnalysisSession(history_replay(ply)))
                acc = SearchInfoAccumulator(root, wdl_enabled=True, experimental=manifest.source)
                info = USIParser.parse_info(f"depth 8 multipv {rank} score cp 30 nodes {nodes} "
                                            f"rrwdl v1 {MODEL_ID} {phase} 640 100 260 pv K*6f")
                acc.update(info)
                self.assertIsNone(acc.snapshot().candidates[0].latest_wdl)
                self.assertIsNone(acc.snapshot().candidates[0].latest_score.info.wdl)
                reply = USIParser.parse_bestmove("K*6f" if matches else "B*6f")
                candidate = acc.snapshot(reply).candidates[0]
                self.assertEqual(candidate.latest_score.sequence, 1)
                self.assertEqual(candidate.latest_wdl is not None, entitled)
                if entitled:
                    self.assertEqual(candidate.latest_wdl.black_wdl.kind, WDLKind.EXPERIMENTAL)
                    self.assertEqual(candidate.latest_wdl.black_wdl.win, 640 if ply == 4 else 260)

    def test_later_pv_or_rank_two_withdraws_candidate_and_unknown_is_unclassified(self):
        source = load_experimental_manifest(self.path).source
        first = USIParser.parse_info(f"score cp 30 nodes 12000 rrwdl v1 {MODEL_ID} placement 640 100 260 pv K*6f")
        reply = USIParser.parse_bestmove("K*6f")
        for later in ("score cp 35 pv K*6f", "multipv 2 score cp 10 pv R*6f"):
            acc = SearchInfoAccumulator(context(AnalysisSession(history_replay(4))), wdl_enabled=True, experimental=source)
            acc.update(first)
            acc.update(USIParser.parse_info(later))
            self.assertIsNone(acc.snapshot(reply).candidates[0].latest_wdl)
        unknown = USIParser.parse_info("rrwdl v1 ordinary-model placement 640 100 260 pv K*6f")
        self.assertIs(unknown.wdl.kind, WDLKind.UNCLASSIFIED)

    def test_stage3_rejects_unreviewed_distribution_manifest(self):
        self.path.write_text('{"schema": 1, "status": "experimental_distribution"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "配布原本"):
            load_experimental_manifest(self.path)

    def test_stage3_package_checks_files_and_exact_search_defaults(self):
        from hashlib import sha256

        executable = self.root / "RokuRokuShogi-WDL-Experimental.exe"
        (self.root / "engine_options.txt").write_bytes(b"configuration")
        preset = replace(reference_manifest(self.path).reference,
                         files=(("engine_options.txt", 13, sha256(b"configuration").hexdigest()),),
                         required_options=(("MultiPV", "1"),), optional_options=(("GenerateAllLegalMoves", "false"),))
        valid = "name MultiPV type spin default 1 min 1 max 800"
        self.assertEqual(preset.package_problem(executable, (valid,), None), "")
        self.assertIn("MultiPV", preset.package_problem(executable, (valid.replace("default 1", "default 2"),), None))
        self.assertIn("MultiPV", preset.package_problem(executable, (valid, valid), None))
        self.assertIn("GenerateAllLegalMoves", preset.package_problem(
            executable, (valid, "name GenerateAllLegalMoves type check default true"), None))
        (self.root / "engine_options.txt").write_bytes(b"Configuration")
        self.assertIn("engine_options.txt", preset.package_problem(executable, (valid,), None))

    def test_stage3_accepts_only_last_completed_in_band_unqualified_drop_pv(self):
        source = load_experimental_manifest(self.path).source
        root = context(AnalysisSession(history_replay(5)))
        suffix = f"depth 8 nodes 12000 rrwdl v1 {MODEL_ID} placement 640 100 260 pv K*6f"
        reply = USIParser.parse_bestmove("K*6f")
        for score, last, expected in (
            ("score cp -1500", True, True), ("score cp 1500", True, True),
            ("score cp 1501", True, False), ("score cp -1501", True, False),
            ("score cp 0 lowerbound", True, False), ("score mate 1", True, False),
            ("", True, False), ("score cp 10", False, False),
        ):
            with self.subTest(score=score, last=last):
                acc = SearchInfoAccumulator(root, wdl_enabled=True, experimental=source, strict_reference=True)
                info = USIParser.parse_info(f"{score} {suffix}".strip())
                acc.update(info)
                candidate = acc.snapshot(reply, info.raw_text if last else "string later").candidates[0]
                self.assertEqual(candidate.latest_wdl is not None, expected)
                if expected:
                    self.assertEqual(candidate.latest_wdl.black_wdl.win, 260)

    def test_stage3_old_reply_is_rejected_after_pause_and_at_phase_boundary(self):
        history = mock_history()
        preset = reference_manifest(self.path).reference
        match = MatchController()
        searches = []
        black = AIPlayer("black", "", reference_preset=preset)
        white = AIPlayer("white", "", reference_preset=preset)
        for player in (black, white):
            player._search_requested.connect(searches.append)
        match.setup_players(black, white)
        match.new_game(defer_start=True)
        match.use_reference_continuation(preset.prefix, preset.censor_at)
        match.complete_preparation()
        for move in history[:11]:
            self.assertTrue(match.submit_ai_move(searches[-1].request, move))
        old = searches[-1]
        self.assertTrue(match.pause())
        self.assertTrue(match.complete_pause(match.stopping_search))
        self.assertTrue(match.resume())
        resumed = searches[-1]
        self.assertEqual(resumed.go_command, "go nodes 12000")
        self.assertNotEqual(resumed.request, old.request)
        self.assertFalse(match.submit_ai_move(old.request, history[11]))
        self.assertTrue(match.submit_ai_move(resumed.request, history[11]))
        self.assertEqual(searches[-1].go_command, "go nodes 50000")
        self.assertFalse(match.submit_ai_move(resumed.request, history[11]))
        self.assertEqual(len(match.position.move_history), 12)


class ExperimentalWDLGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="roku-experimental-gui-")))
        self.addCleanup(self.app.setPalette, QPalette(self.app.palette()))
        self.app.setPalette(analysis_palette(os.environ.get("ROKU_ANALYSIS_TEST_THEME") == "dark"))
        self.window = MainWindow(kifu_settings=QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat))
        self.window.resize(1100, 750)
        show_before_engine_start(self.window)
        self.game = self.window.controller
        self.panel = self.window.search_panel
        self.white_mode = None
        _, self.arguments, self.log = mock_experimental_manifest(self.root)

        def worker(side, **kwargs):
            arguments = self.arguments
            if self.white_mode is not None and side == "white":
                arguments = (*arguments[:-1], self.white_mode)
            return AIWorker(side, arguments=arguments, **kwargs)

        self.enterContext(patch("source.controller.game_controller.AIWorker", worker))
        self.addCleanup(self.close)

    def wait(self, predicate):
        self.assertTrue(wait_for_qt(predicate, seconds=10), self.game.experimental_wdl_status())

    def close(self):
        with patch.object(self.window.file_actions.dialogs, "choose_exit", return_value="cancel"):
            self.window.close()
        self.wait(lambda: not self.window.isVisible() and not self.game._engines)
        destroy_widgets(self.window, self.window.debug_window)

    def finish(self):
        self.wait(lambda: self.game.match_controller.is_ended() and not self.game._engines)

    def commands(self):
        return [line for path in self.logs() for line in path.read_text(encoding="utf-8").splitlines()]

    def test_stage3_switches_both_seats_without_restart_and_needs_separate_consent(self):
        self.enterContext(patch.object(ReferenceWDLPreset, "package_problem", return_value=""))
        path, _, _ = mock_experimental_manifest(self.root)
        manifest = reference_manifest(path)
        settings = matching_settings() | {"black_search_settings": SearchSettings(SearchMode.DEPTH, 2)}
        self.game.new_game_from_settings(settings, experimental_manifest=manifest)
        self.finish()
        self.assertIn("要求はOFF", self.game.experimental_wdl_status()[0])
        self.assertEqual(len(self.logs()), 2)
        for log in self.logs():
            commands = log.read_text(encoding="utf-8").splitlines()
            positions = [(len(line.partition(" moves ")[2].split()), commands[index + 1])
                         for index, line in enumerate(commands) if line.startswith("position ")]
            self.assertTrue(any(root == 12 or root == 13 for root, _ in positions))
            self.assertTrue(all(go == ("go nodes 12000" if root < 12 else "go nodes 50000") for root, go in positions))
            self.assertEqual(commands.count("usi"), 1)
            self.assertIn(SHOW, commands)
            self.assertNotIn(ALLOW, commands)
        self.assertEqual(self.game._match_settings["black_search_settings"], settings["black_search_settings"])
        self.assertEqual(self.game.win_rate_history().points, ())

    def test_stage3_terminal_undo_restores_placement_limit_and_never_reconsents(self):
        self.enterContext(patch.object(ReferenceWDLPreset, "package_problem", return_value=""))
        path, _, _ = mock_experimental_manifest(self.root)
        manifest = reference_manifest(path, censor_at=12)
        self.game.new_game_from_settings(matching_settings(), experimental_manifest=manifest, experimental_consent=True)
        self.finish()
        match = self.game.match_controller
        self.assertIs(match.result.reason, EndReason.INTERRUPTED)
        self.assertEqual(len(match.position.move_history), 12)
        self.assertEqual(self.commands().count(ALLOW), 2)
        before = set(self.logs())
        self.game.undo_move()
        self.finish()
        logs = set(self.logs()) - before
        self.assertEqual(len(logs), 2)
        sent = [line for log in logs for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([line for line in sent if line.startswith("go ")], ["go nodes 12000"])
        self.assertNotIn(ALLOW, sent)
        self.assertIn("終局後の待った", self.game.experimental_wdl_status()[0])

    def test_stage3_wdl_manual_and_auto_save_match_both_seats_usi_limits(self):
        self.enterContext(patch.object(ReferenceWDLPreset, "package_problem", return_value=""))
        path, _, _ = mock_experimental_manifest(self.root)
        manifest = reference_manifest(path)
        for consent in (False, True):
            with self.subTest(consent=consent):
                archive = self.root / str(consent)
                archive.mkdir()
                settings = matching_settings() | {
                    "autosave": AutosaveSettings(True, archive),
                    "black_search_settings": SearchSettings(SearchMode.DEPTH, 2),
                    "white_search_settings": SearchSettings(SearchMode.MOVETIME, 300),
                }
                before = set(self.logs())
                self.game.new_game_from_settings(settings, experimental_manifest=manifest, experimental_consent=consent)
                self.finish()
                self.wait(lambda: not self.window.file_actions.saves.busy)
                automatic, = archive.glob("*.ki2")
                loaded = load_ki2(automatic)
                snapshot = self.game.capture_match_record()
                self.assertEqual(loaded.record, snapshot.record)
                self.assertEqual(loaded.facts.final_position_key, snapshot.position_key)
                self.assertIsNone(loaded.record.black.search)
                self.assertIsNone(loaded.record.white.search)
                phase_search = loaded.record.metadata.phase_search
                self.assertEqual(phase_search.preset_id, "C0001")
                self.assertEqual(phase_search.prescribed_opening.moves, loaded.record.placement.moves[:4])
                logs = set(self.logs()) - before
                self.assertEqual(len(logs), 2)
                for log in logs:
                    commands = log.read_text(encoding="utf-8").splitlines()
                    self.assertEqual(ALLOW in commands, consent)
                    turns = [(len(line.partition(" moves ")[2].split()), commands[index + 1])
                             for index, line in enumerate(commands) if line.startswith("position ")]
                    seat = phase_search.black if turns[0][0] == 0 else phase_search.white
                    self.assertEqual({go for root, go in turns if root < 12}, {f"go nodes {seat.placement.value}"})
                    self.assertEqual({go for root, go in turns if root >= 12}, {f"go nodes {seat.match.value}"})
                    self.assertEqual((seat.placement.value, seat.match.value), (12_000, 50_000))
                manual = self.root / f"manual-{consent}.ki2"
                with patch.object(self.window.file_actions.dialogs, "choose_save",
                                  return_value=SaveChoice(str(manual), Ki2OutputFormat.ENRICHED)):
                    self.assertTrue(self.window.file_actions.save())
                self.wait(lambda: not self.window.file_actions.saves.busy)
                self.assertEqual(load_ki2(manual).record, loaded.record)
                copy = self.root / f"copy-{consent}.ki2"
                save_ki2(Ki2SavePlan(loaded, copy))
                reread = load_ki2(copy)
                self.assertEqual(reread.record, loaded.record)
                self.assertIn("通常対局の実効探索設定", detail_text(reread))
                self.assertIn("指定配置（開始時の予定・確定4/4手）", detail_text(reread))

    def test_stage3_wdl_partial_rrkifu_and_first_battle_position_keep_plan(self):
        self.enterContext(patch.object(ReferenceWDLPreset, "package_problem", return_value=""))
        path, _, _ = mock_experimental_manifest(self.root)
        manifest = reference_manifest(path)
        archive = self.root / "archive"
        archive.mkdir()
        match = self.game.match_controller
        timer = ManualTimer()
        now = [0.0]
        match._now = lambda: now[0]
        match._schedule_ai_move = timer.arm
        settings = matching_settings() | {
            "autosave": AutosaveSettings(True, archive, interrupted=True), "ai_move_min_ms": 1000,
        }
        self.game.new_game_from_settings(settings, experimental_manifest=manifest, experimental_consent=True)

        def commit():
            self.wait(lambda: match.state is GameState.WAIT_AI_MOVE)
            now[0] += 2
            timer.active()

        commit()
        self.wait(lambda: match.state is GameState.WAIT_AI_MOVE)
        self.assertTrue(self.game.pause_match())
        paused = self.game.capture_match_record().record
        self.assertEqual(paused.placement.plies, 1)
        self.assertEqual(paused.metadata.phase_search.prescribed_opening.plies, 4)
        self.game.interrupt_match()
        self.finish()
        self.wait(lambda: not self.window.file_actions.saves.busy)
        partial, = archive.glob("*.rrkifu")
        loaded = load_placement_file(partial)
        self.assertEqual(loaded.record.metadata.phase_search, paused.metadata.phase_search)
        self.assertEqual(loaded.record.placement, paused.placement)
        self.assertIs(loaded.record.result.reason, RecordedEndReason.INTERRUPTED)
        self.assertIn("確定1/4手", detail_text(loaded))

        self.game.undo_move()
        self.wait(lambda: match.state is GameState.WAIT_AI_MOVE)
        self.assertEqual(self.game.capture_match_record().record.metadata.phase_search, paused.metadata.phase_search)
        self.assertTrue(self.game.pause_match())
        self.assertTrue(self.game.resume_match())
        self.assertEqual(len(match.position.move_history), 0)
        for _ in range(12):
            commit()
        snapshot = self.game.capture_match_record()
        self.assertEqual((snapshot.record.placement.plies, snapshot.record.moves), (12, ()))
        boundary = self.root / "battle-start.ki2"
        save_ki2(Ki2SavePlan(snapshot, boundary))
        self.assertEqual(load_ki2(boundary).record, snapshot.record)
        self.assertEqual(snapshot.record.metadata.phase_search, paused.metadata.phase_search)
        self.game.interrupt_match()
        self.finish()
        self.wait(lambda: not self.window.file_actions.saves.busy)

    def test_stage3_wdl_pending_save_keeps_old_plan_across_side_swap_and_new_match(self):
        self.enterContext(patch.object(ReferenceWDLPreset, "package_problem", return_value=""))
        path, _, _ = mock_experimental_manifest(self.root)
        manifest = reference_manifest(path)
        archive = self.root / "archive"
        archive.mkdir()
        started = Event()
        release = Event()
        self.addCleanup(release.set)

        def hold(event, directory, *, cancelled):
            started.set()
            if not release.wait(10):
                raise RuntimeError("保存の再開待ちが時間切れ")
            return save_autosave(event, directory, cancelled=cancelled)

        settings = matching_settings() | {
            "autosave": AutosaveSettings(True, archive),
            "black_search_settings": SearchSettings(SearchMode.DEPTH, 3),
            "white_search_settings": SearchSettings(SearchMode.NODES, 6000),
        }
        with patch("source.gui.kifu_save_worker.save_autosave", side_effect=hold):
            try:
                self.game.new_game_from_settings(settings, experimental_manifest=manifest)
                self.finish()
                self.wait(started.is_set)
                first = self.game.capture_match_record()
                match = self.game.match_controller
                self.game._start_rematch(RematchRequest(self.game._series_id, match.match_id, Adjudication.SWAP))
                self.finish()
                normal = self.game.capture_match_record().record
                self.assertIsNone(normal.metadata.phase_search)
                self.assertEqual(normal.black.search, effective_search_settings(self.game.match_clock,
                                                                                settings["white_search_settings"]))
                self.assertEqual(normal.white.search, effective_search_settings(self.game.match_clock,
                                                                                settings["black_search_settings"]))
                self.assertTrue(self.window.file_actions.saves.busy)
                self.game.new_game_from_settings(settings | {"autosave": AutosaveSettings()})
                self.finish()
                self.assertIsNone(self.game.capture_match_record().record.metadata.phase_search)
            finally:
                release.set()
        self.wait(lambda: not self.window.file_actions.saves.busy)
        records = [load_ki2(item).record for item in archive.glob("*.ki2")]
        self.assertCountEqual(records, [first.record, normal])

    def test_ordinary_search_metadata_keeps_each_search_mode_and_matches_usi(self):
        for black, white in (
            (SearchSettings(SearchMode.DEPTH, 3), SearchSettings(SearchMode.NODES, 6000)),
            (SearchSettings(SearchMode.CLOCK), SearchSettings(SearchMode.MOVETIME, 300)),
        ):
            with self.subTest(black=black.mode, white=white.mode):
                before = set(self.logs())
                settings = matching_settings() | {
                    "time_mode": "main_time", "black_main_time_min": 3, "white_main_time_min": 3,
                    "black_search_settings": black, "white_search_settings": white,
                }
                self.game.new_game_from_settings(settings)
                self.finish()
                destination = self.root / f"ordinary-{black.mode.value}.ki2"
                save_ki2(Ki2SavePlan(self.game.capture_match_record(), destination))
                record = load_ki2(destination).record
                self.assertIsNone(record.metadata.phase_search)
                self.assertEqual(record.black.search, effective_search_settings(self.game.match_clock, black))
                self.assertEqual(record.white.search, effective_search_settings(self.game.match_clock, white))
                logs = set(self.logs()) - before
                self.assertEqual(len(logs), 2)
                for log in logs:
                    commands = log.read_text(encoding="utf-8").splitlines()
                    first = next(line for line in commands if line.startswith("position "))
                    seat = record.white if first.partition(" moves ")[2].split() else record.black
                    turns = [line for line in commands if line.startswith("go ")]
                    self.assertTrue(turns)
                    for go in turns:
                        if seat.search.mode is SearchMode.CLOCK:
                            self.assertRegex(go, r"^go btime \d+ wtime \d+ byoyomi 0$")
                        else:
                            self.assertEqual(go, f"go {seat.search.mode.value} {seat.search.value}")

    def logs(self):
        return tuple(self.root.glob(f"{self.log.stem}-*{self.log.suffix}"))

    def configure(self, dialog, manifest):
        clock = dialog.time_settings.mode_combo
        clock.setCurrentIndex(clock.findData("none"))
        dialog.show_game_result_check.setChecked(False)
        dialog.ai_move_min_combo.setCurrentIndex(dialog.ai_move_min_combo.findData(0))
        for chooser in (dialog.black_engine_combo, dialog.white_engine_combo):
            chooser.setCurrentText(sys._base_executable)
        _, mode, inputs = dialog._search_rows["common"]
        mode.setCurrentIndex(mode.findData(SearchMode.NODES))
        inputs[SearchMode.NODES].setText("12000")
        dialog.set_experimental_manifest(manifest)
        self.assertFalse(dialog.experimental_wdl_check.isChecked())
        dialog.experimental_wdl_check.setChecked(True)

    def test_experimental_gui_cancel_then_consent_graph_and_no_rematch_carry(self):
        dialog = self.window.match_setting_dialog
        end = EndSettings.from_mapping(dialog._get_end_settings())
        path, self.arguments, self.log = mock_experimental_manifest(self.root, end=end)

        def cancel():
            self.configure(dialog, path)
            dialog.reject()
            return dialog.result()

        match = self.game.match_controller
        original = match.match_id
        with patch.object(dialog, "exec", side_effect=cancel):
            self.window._on_match_clicked()
        self.assertEqual(match.match_id, original)
        self.assertFalse(dialog.experimental_wdl_check.isChecked())
        self.assertFalse(self.logs())

        def accept():
            self.assertFalse(dialog.experimental_wdl_check.isChecked())
            self.configure(dialog, path)
            dialog.accept()
            return dialog.result()

        with patch.object(dialog, "exec", side_effect=accept):
            self.window._on_match_clicked()
        self.finish()
        self.assertEqual(self.commands().count(ALLOW), 2)
        self.assertEqual(len(self.logs()), 2)
        for path in self.logs():
            sent = path.read_text(encoding="utf-8").splitlines()
            self.assertLess(sent.index(SHOW), sent.index(ALLOW))
            self.assertLess(sent.index(ALLOW), sent.index("isready"))
        points = self.game.win_rate_history().points
        self.assertEqual([point.ply for point in points], list(range(4, 12)))
        self.assertTrue(all(point.wdl.kind is WDLKind.EXPERIMENTAL for point in points))
        self.assertTrue(self.panel.experimental_button.isVisible())
        self.assertIn("参考値", self.panel.experimental_status.text())
        self.panel.expand.setChecked(True)
        self.panel.tabs.setCurrentIndex(1)
        self.panel.graph_mode.setCurrentIndex(1)
        self.panel.enlarge.click()
        graph = self.panel._expanded_graph
        graph._show_point(points[0])
        self.assertIn("試験的推定", graph.details.text())
        self.assertIn(MODEL_ID, graph.details.text())
        self.panel._dialog.close()
        self.game._start_rematch(RematchRequest(self.game._series_id, match.match_id, Adjudication.SWAP))
        self.finish()
        self.assertEqual(self.commands().count(ALLOW), 2)
        self.assertEqual(self.game.win_rate_history().points, ())
        self.assertEqual(self.game.experimental_wdl_status(), ("", ""))

    def test_experimental_gui_normal_wdl_does_not_accept_unsolicited_trial(self):
        _, self.arguments, self.log = mock_experimental_manifest(self.root, mode="unsolicited")
        self.game.new_game_from_settings(matching_settings())
        self.finish()
        self.assertEqual(self.commands().count(SHOW), 2)
        self.assertNotIn(ALLOW, self.commands())
        self.assertEqual(self.game.win_rate_history().points, ())
        self.assertTrue(self.game.evaluation_history().points)

    def test_experimental_gui_evaluation_mismatch_or_unsupported_peer_denies_both(self):
        path, _, _ = mock_experimental_manifest(self.root)
        manifest = load_experimental_manifest(path)
        for bad_manifest, white_mode, reason in (
            (replace(manifest, evaluation_sha256="0" * 64), None, "評価ファイル"),
            (manifest, "unsupported", "後手AI｜必要なWDL"),
            (replace(manifest, continuation_nodes=40000), None, "分けられません"),
        ):
            with self.subTest(reason=reason):
                self.white_mode = white_mode
                self.game.new_game_from_settings(matching_settings(), experimental_manifest=bad_manifest)
                self.finish()
                self.assertNotIn(ALLOW, self.commands())
                self.assertIn(reason, self.game.experimental_wdl_status()[0])
                self.assertEqual(self.game.win_rate_history().points, ())
                self.assertTrue(self.game.evaluation_history().points)
