from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, enumerate as threads
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

from qt_test_support import destroy_main_window, run_events_for
from source.controller.end_settings import Adjudication
from source.controller.match_clock import ClockResult
from source.controller.match_controller import EndReason, GameState, MatchOutcome, MatchResult
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.gui.autosave_preferences import load_autosave_preferences
from source.gui.kifu_dialogs import SaveChoice
from source.gui.kifu_save_worker import autosave_destinations, save_autosave
from source.gui.main_window import MainWindow
from source.kifu import ki2_writer as writer
from source.kifu.autosave import AutosaveSettings, BASIC_APPROVAL_VERSION
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind as Error
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_writer import Ki2OutputFormat as Format
from source.kifu.model import ClockSampleKind, RecordState
from source.kifu.placement_file import load_placement_file
from test_engine_communication import FIXTURE, PYTHON
from test_impasse import contested_position
from test_ki2_reader import artificial_document, cycle_document, standard_document


class AutosaveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = MainWindow(kifu_settings=self.settings)
        self.addCleanup(destroy_main_window, self.window)
        self.window.show()
        self.game = self.window.controller
        self.match = self.game.match_controller
        self.actions = self.window.file_actions
        self.saves = self.actions.saves
        self.options = AutosaveSettings(True, self.root, interrupted=True)
        self.events = []
        self.products = []
        self.game._on_autosave = self.observe
        self.saves.auto_saved.connect(lambda event, result: self.products.append((event, result)))
        self.addCleanup(self.close)

    def observe(self, event):
        self.assertEqual(self.match.state, GameState.ENDED)
        self.assertFalse(self.match.has_active_search)
        self.assertIsNone(self.match.match_clock.turn_started_at)
        self.events.append(event)
        return self.saves.submit_auto(event)

    def wait(self, predicate):
        deadline = monotonic() + 6
        while not predicate() and monotonic() < deadline:
            self.app.processEvents()
            sleep(.002)
        self.assertTrue(predicate(), "Qt処理の完了待ちが時間切れ")

    def close(self):
        with (patch.object(self.actions.dialogs, "choose_exit", return_value="cancel"),
              patch.object(self.actions.dialogs, "confirm", return_value=True)):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.saves.busy and not self.game._engines)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def start(self, *, autosave=None, position=None, **settings):
        if position is None:
            position = parse_ki2(standard_document()).record.initial_position.to_position()
        if autosave is None:
            autosave = self.options
        self.game._request_new_game({"autosave": autosave, "black_name": "先手例", "white_name": "後手例",
                                     **settings}, position)

    def end(self):
        self.assertTrue(self.game.resign(self.game.human_turn_to_resign()))

    def compare(self):
        self.wait(lambda: not self.saves.busy)
        for event, result in self.products:
            if result.destination.suffix == ".rrkifu":
                loaded = load_placement_file(result.destination)
                key = loaded.position_key
            else:
                loaded = load_ki2(result.destination)
                key = loaded.facts.final_position_key
            self.assertEqual(loaded.record, event.captured.record)
            self.assertEqual(key, event.captured.position_key)

    def hold_saves(self, *, manual=False):
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        run = writer.save_ki2 if manual else save_autosave

        def block(*args, **kwargs):
            entered.set()
            if not release.wait(6):
                raise RuntimeError("検証用の保存待ちが時間切れ")
            return run(*args, **kwargs)

        patcher = patch("source.gui.kifu_save_worker." + ("save_ki2" if manual else "save_autosave"), block)
        patcher.start()
        self.addCleanup(patcher.stop)
        return entered, release

    def manual(self, path):
        with patch.object(self.actions.dialogs, "choose_save", return_value=SaveChoice(str(path), Format.ENRICHED)):
            self.assertTrue(self.actions.save())

    def confirm_exit(self, mode):
        with patch.object(self.actions.dialogs, "choose_exit", return_value=mode) as choice:
            self.window.close()
        return choice

    def test_preferences_initial_values_and_cancelled_edits(self):
        dialog = self.window.match_setting_dialog
        self.assertEqual(load_autosave_preferences(self.settings), AutosaveSettings())
        dialog.auto_save_check.setChecked(True)
        dialog.save_dir_edit.setText(str(self.root))
        with patch.object(dialog, "exec", return_value=0):
            self.window._on_match_clicked()
        self.assertEqual(load_autosave_preferences(self.settings), AutosaveSettings())
        self.assertFalse(dialog.auto_save_check.isChecked())
        self.assertFalse(self.events)

    def test_basic_approval_persists_only_on_valid_accepted_new_game(self):
        dialog = self.window.match_setting_dialog

        def accept():
            dialog.auto_save_check.setChecked(True)
            dialog.save_interrupted_check.setChecked(True)
            dialog.save_dir_edit.setText(str(self.root))
            dialog.kifu_format_combo.setCurrentIndex(1)
            with patch("source.gui.match_setting_dialog.KifuDialogs.confirm", return_value=True) as approve:
                dialog.accept()
                self.wait(lambda: dialog.autosave_to_remember is not None)
                approve.assert_called_once()
            return 1

        with patch.object(dialog, "exec", side_effect=accept):
            self.window._on_match_clicked()
        fresh = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        self.assertEqual(load_autosave_preferences(fresh), self.game.autosave_settings)
        self.assertEqual(self.game.autosave_settings, replace(self.options, format=Format.BASIC,
                                                            basic_approval_version=BASIC_APPROVAL_VERSION))
        self.assertFalse(self.settings.contains("kifu/saveDirectory"))
        old_id = self.match.match_id
        with (patch.object(dialog, "exec", return_value=1),
              patch.object(dialog, "get_settings", return_value={"mutual_entry_plies": 0, "autosave": AutosaveSettings()})):
            self.window._on_match_clicked()
        self.assertEqual(self.match.match_id, old_id)
        self.assertEqual(load_autosave_preferences(fresh).format, Format.BASIC)

    def test_settings_invalid_destination_can_start_without_persisting(self):
        dialog = self.window.match_setting_dialog
        self.start()
        self.end()
        self.compare()
        dialog.auto_save_check.setChecked(True)
        with patch("source.gui.match_setting_dialog.KifuDialogs.confirm", return_value=True) as confirm:
            dialog.accept()
        self.assertIn("今回だけ", confirm.call_args.args[2])
        self.assertFalse(dialog.get_settings()["autosave"].enabled)
        self.assertIsNone(dialog.autosave_to_remember)
        self.assertEqual(load_autosave_preferences(self.settings), AutosaveSettings())

    def test_directory_creation_requires_confirmation(self):
        dialog = self.window.match_setting_dialog
        directory = self.root / "new"
        dialog.auto_save_check.setChecked(True)
        dialog.save_dir_edit.setText(str(directory))
        with patch("source.gui.match_setting_dialog.KifuDialogs.confirm", side_effect=(False, False)) as confirm:
            dialog.accept()
            self.wait(lambda: confirm.call_count == 2)
        self.assertFalse(directory.exists())
        with patch("source.gui.match_setting_dialog.KifuDialogs.confirm", return_value=True) as confirm:
            dialog.accept()
            self.wait(directory.is_dir)
            self.wait(lambda: dialog.autosave_to_remember is not None)
        confirm.assert_called_once()
        self.assertEqual(dialog.get_settings()["autosave"].directory, directory)

    def test_all_twelve_terminal_reasons_roundtrip(self):
        winners = {EndReason.CHECKMATE, EndReason.RESIGNATION, EndReason.TIMEOUT, EndReason.ILLEGAL_MOVE,
                   EndReason.PERPETUAL_CHECK}
        draws = {EndReason.REPETITION, EndReason.MUTUAL_ENTRY}
        for reason in EndReason:
            with self.subTest(reason=reason):
                if reason is EndReason.CHECKMATE:
                    document = artificial_document({"2b": "R", "3b": "G", "2c": "G"})
                    self.start(position=parse_ki2(document).record.initial_position.to_position())
                    self.assertTrue(self.game.submit_human_move(Move("2b", "1b")))
                else:
                    outcome = MatchOutcome.NO_OUTCOME
                    if reason in winners:
                        outcome = MatchOutcome.BLACK_WIN
                    elif reason in draws:
                        outcome = MatchOutcome.DRAW
                    self.start()
                    self.match._end_game(MatchResult(outcome, reason))
                self.wait(lambda: not self.saves.busy)
                self.assertEqual(load_ki2(self.products[-1][1].destination).record.result.reason.value, reason.value)
        self.assertEqual(self.saves.succeeded, 12)
        self.compare()

    def test_normal_move_does_not_save_and_impasse_is_preserved(self):
        self.start(position=contested_position(8), mutual_entry_enabled=True, mutual_entry_plies=1,
                   impasse_scoring_enabled=True, mutual_entry_adjudication=Adjudication.IMPASSE)
        self.assertFalse(self.events)
        self.assertTrue(self.game.submit_human_move(Move("6b", "5b")))
        score = self.events[-1].captured.record.result.impasse
        self.assertEqual((score.black_points, score.white_points), (17, 13))
        self.compare()
        self.start()
        self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
        self.assertEqual(self.saves.accepted, 1)

    def test_preparing_and_placement_endings_are_excluded(self):
        self.assertFalse(self.game.can_autosave_interruption())
        self.game.new_game_from_settings({"autosave": self.options})
        self.game.interrupt_match()
        self.assertEqual(len(self.events), 1)
        self.assertIs(self.events[0].captured.record.result.state, RecordState.INTERRUPTED)
        self.assertEqual(self.events[0].captured.record.placement.plies, 0)
        self.compare()
        with patch.object(self.game, "_start_engines"):
            self.start()
        self.assertIs(self.match.state, GameState.PREPARING)
        self.game.interrupt_match()
        self.assertEqual(len(self.events), 1)

    def test_disabled_and_interruption_policy_and_accepted_new_game(self):
        self.start(autosave=replace(self.options, enabled=False))
        self.end()
        self.start(autosave=replace(self.options, interrupted=False))
        self.game.interrupt_match()
        self.assertEqual(self.saves.accepted, 0)
        self.start(black_name="旧局")
        self.game.new_game_from_settings({"autosave": AutosaveSettings(), "black_name": "新局"})
        self.compare()
        self.assertEqual(self.products[0][0].captured.record.black.name, "旧局")
        self.assertEqual(self.products[0][0].captured.record.plies, 0)
        self.assertIs(self.products[0][0].captured.record.result.state, RecordState.INTERRUPTED)

    def test_final_placement_zero_ply_and_busy_public_capture(self):
        self.game.new_game_from_settings({"autosave": self.options})
        pieces = ("K", "G", "S", "N", "L", "R")
        for ply in range(11):
            rank = "a" if ply % 2 else "f"
            self.assertTrue(self.game.submit_human_move(Move(None, f"{ply // 2 + 1}{rank}", drop_piece=pieces[ply // 2])))
        notify = self.match.on_game_over

        def check(value):
            with self.assertRaises(Ki2SaveError) as caught:
                self.game.capture_game_record()
            self.assertIs(caught.exception.kind, Error.CAPTURE_BUSY)
            self.assertEqual(len(self.events), 1)
            notify(value)

        with (patch.object(self.match, "on_game_over", side_effect=check),
              patch.object(self.match.position, "get_game_result", return_value="black")):
            self.assertTrue(self.game.submit_human_move(Move(None, "6a", drop_piece="R")))
        self.assertEqual(self.events[0].plies, 0)
        self.compare()

    def test_timed_out_tentative_move_is_not_saved(self):
        self.start(time_mode="increment", increment_ms=5000, lose_on_time=True)
        before = self.game.capture_game_record()
        with patch.object(self.match.match_clock, "finish_turn", return_value=ClockResult(True, 5001)):
            self.assertFalse(self.game.submit_human_move(Move("6e", "6d")))
        after = self.events[0].captured
        self.assertEqual(after.position_key, before.position_key)
        self.assertFalse(after.record.moves)
        clock = after.record.metadata.clock_snapshot
        self.assertIs(clock.kind, ClockSampleKind.END)
        self.assertEqual(clock.committed.black_ms, 0)
        self.assertIsNone(clock.visible_side)
        self.compare()

    def test_capture_and_admission_exceptions_preserve_result_and_notification(self):
        self.start()
        with patch.object(self.game, "_capture_record", side_effect=RuntimeError("取得エラー")):
            self.end()
        self.assertEqual(self.saves.unaccepted, 1)
        self.assertIs(self.match.result.reason, EndReason.RESIGNATION)
        self.start()
        with (patch.object(self.game, "_on_autosave", side_effect=RuntimeError("受付エラー")),
              self.assertLogs("source.controller.match_controller", level="ERROR")):
            self.end()
        self.assertIs(self.match.result.reason, EndReason.RESIGNATION)
        self.assertIn("投了", self.window.status_label.text())

    def test_confirmed_rematch_reuses_capture_and_rejected_rematch_still_saves(self):
        for method, confirmed in ((Adjudication.RESTART, False), (Adjudication.SWAP, True), (Adjudication.RESTART, True)):
            with self.subTest(method=method, confirmed=confirmed):
                self.start(repetition_adjudication=method)
                with (patch.object(self.game, "_confirm_rematch", return_value=confirmed),
                      patch.object(self.game, "_capture_record", wraps=self.game._capture_record) as capture):
                    self.match._adjudicate(EndReason.REPETITION, method)
                    self.wait(lambda: not self.game.rematch_pending and not self.saves.busy)
                capture.assert_called_once()
                old = self.events[-1].captured
                if confirmed:
                    self.assertIs(self.game.finished_matches[0].captured_record, old)
                    self.assertEqual(self.game._match_settings["black_name"], "後手例" if method is Adjudication.SWAP else "先手例")
                    self.assertEqual(self.game.autosave_settings, self.options)
                else:
                    self.assertEqual(self.game.finished_matches, ())
        self.assertEqual(self.saves.succeeded, 4)
        interrupted = [event for event in self.events if event.captured.record.result.state is RecordState.INTERRUPTED]
        self.assertEqual(len(interrupted), 1)
        self.assertEqual(interrupted[0].captured.record.placement.plies, 0)
        self.compare()

    def test_undo_and_reend_keep_distinct_pending_captures(self):
        entered, release = self.hold_saves()
        self.start()
        self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
        self.end()
        self.wait(entered.is_set)
        first = self.events[-1]
        self.match._end_game(self.match.result)
        self.match.on_game_over("black")
        self.assertFalse(self.saves.submit_auto(first))
        self.game.undo_move()
        self.end()
        self.assertEqual(self.saves.normal_count, 2)
        self.assertNotEqual(self.events[-1].key, first.key)
        self.assertEqual([event.plies for event in self.events], [1, 0])
        self.assertFalse(self.saves.submit_auto(first))
        release.set()
        self.compare()
        self.assertEqual(self.saves.duplicates, 2)
        self.assertEqual(len({result.destination for _, result in self.products}), 2)

    def test_basic_saved_projection_and_rejected_unapproved_omission(self):
        basic = replace(self.options, format=Format.BASIC, basic_approval_version=BASIC_APPROVAL_VERSION)
        self.start(autosave=basic)
        self.end()
        self.wait(lambda: not self.saves.busy)
        captured, result = self.products[0]
        loaded = load_ki2(result.destination)
        self.assertIn("result.reason", result.omissions)
        self.assertEqual(loaded.record.initial_position, captured.captured.record.initial_position)
        self.assertEqual(loaded.facts.final_position_key, captured.captured.position_key)
        self.assertEqual(loaded.record.result.outcome, captured.captured.record.result.outcome)
        self.assertIsNone(loaded.record.result.reason)
        self.assertIsNone(loaded.record.metadata)
        other = replace(captured, settings=replace(basic, basic_approval_version=0))
        with self.assertRaises(Ki2SaveError) as caught:
            save_autosave(other, self.root, cancelled=None)
        self.assertIs(caught.exception.kind, Error.OMISSIONS_UNAPPROVED)

    def test_collision_candidates_and_single_render_legal_path(self):
        self.start()
        self.end()
        event = replace(self.events[-1], ended_at=datetime(2026, 12, 12, 10))
        self.compare()
        candidates = list(autosave_destinations(event, self.root))
        self.assertEqual(candidates[0].name, "20261212_100000_先手例_vs_後手例_g001.ki2")
        self.assertTrue(candidates[-1].name.endswith("-032.ki2"))
        for path in candidates[:-1]:
            path.write_bytes(b"existing")
        with patch.object(writer, "render_ki2", wraps=writer.render_ki2) as render:
            result = save_autosave(event, self.root, cancelled=None)
            render.assert_called_once()
        self.assertEqual(result.destination, candidates[-1])
        self.assertEqual(load_ki2(result.destination).record, event.captured.record)
        self.assertTrue(all(path.read_bytes() == b"existing" for path in candidates[:-1]))
        with self.assertRaises(Ki2SaveError) as caught:
            save_autosave(event, self.root, cancelled=None)
        self.assertIs(caught.exception.kind, Error.FILE_EXISTS)

    def test_invalid_name_encoding_fails_without_basic_fallback(self):
        self.start(black_name="🐱")
        self.end()
        self.wait(lambda: not self.saves.busy)
        self.assertEqual(self.saves.failed, 1)
        self.assertFalse(self.saves.retryable)
        self.assertFalse(list(self.root.glob("*.ki2")))

    def test_missing_directory_changes_only_retry_destination(self):
        previous = self.root / "missing"
        self.start(autosave=replace(self.options, directory=previous))
        self.end()
        self.wait(lambda: not self.saves.busy)
        event = self.events[0]
        self.assertFalse(previous.exists())
        self.assertIn(event.key, self.saves.retryable)
        self.assertTrue(self.saves.retry(event.key, self.root))
        self.compare()
        self.assertEqual((self.saves.accepted, self.saves.failed, self.saves.succeeded, self.saves.retries), (1, 0, 1, 1))
        self.assertEqual(event.settings.directory, previous)

    def test_retry_limit_and_payload_retention_limit(self):
        for _ in range(4):
            self.start(autosave=replace(self.options, directory=self.root / "missing"))
            self.end()
            self.wait(lambda: not self.saves.busy)
        self.assertEqual((self.saves.failed, len(self.saves.retryable)), (4, 3))
        self.assertNotIn(self.events[0].key, self.saves.retryable)
        self.assertTrue(any("解放" in line for line in self.saves.history))
        key = self.events[-1].key
        for _ in range(2):
            self.assertTrue(self.saves.retry(key, self.root / "missing"))
            self.wait(lambda: not self.saves.busy)
        self.assertFalse(self.saves.retry(key, self.root))
        self.assertEqual((self.saves.accepted, self.saves.failed, self.saves.retries), (4, 4, 2))

    def test_full_queue_manual_warning_and_reserved_shutdown_capture(self):
        entered, release = self.hold_saves()
        for _ in range(8):
            self.start()
            self.end()
        self.wait(entered.is_set)
        self.assertEqual(self.saves.normal_count, 8)
        self.start()
        old_id = self.match.match_id
        dialog = self.window.match_setting_dialog
        with (patch.object(dialog, "exec", return_value=1),
              patch.object(dialog, "get_settings", return_value={"autosave": self.options}),
              patch.object(self.actions.dialogs, "confirm", return_value=False) as warning):
            self.window._on_match_clicked()
            warning.assert_called_once()
        self.assertEqual(self.match.match_id, old_id)
        self.assertFalse(self.match.is_ended())
        self.end()
        self.assertEqual(self.saves.unaccepted, 1)
        self.assertIn("満杯", self.saves.history[-1])
        self.start()
        choice = self.confirm_exit("wait")
        choice.assert_called_once()
        self.assertTrue(self.events[-1].closing)
        self.assertEqual(self.saves.accepted, 9)
        self.assertEqual(self.saves.normal_count, 8)
        release.set()
        self.wait(lambda: self.window.exit_save_review)
        self.assertEqual(self.saves.succeeded, 9)
        self.compare()

    def test_backlogged_rematch_waits_for_slot_then_starts(self):
        entered, release = self.hold_saves()
        for _ in range(6):
            self.start()
            self.end()
        self.wait(entered.is_set)
        self.start(repetition_adjudication=Adjudication.SWAP, automatic_restart=True)
        old = self.match.match_id
        self.match._adjudicate(EndReason.REPETITION, Adjudication.SWAP)
        self.wait(lambda: self.game.rematch_held_for_autosave)
        self.assertEqual(self.match.match_id, old)
        self.assertIsNone(self.match.match_clock.turn_started_at)
        self.assertIn("指し直し保留", self.window.autosave_status.text())
        release.set()
        self.wait(lambda: self.match.match_id != old)
        self.assertIs(self.game.finished_matches[0].captured_record, self.events[-1].captured)
        self.compare()

    def test_backlogged_rematch_cancellation_keeps_old_autosave(self):
        entered, release = self.hold_saves()
        for _ in range(6):
            self.start()
            self.end()
        self.wait(entered.is_set)
        self.start(repetition_adjudication=Adjudication.RESTART, automatic_restart=True)
        self.match._adjudicate(EndReason.REPETITION, Adjudication.RESTART)
        self.wait(lambda: self.game.rematch_held_for_autosave)
        self.game.interrupt_match()
        self.assertFalse(self.game.rematch_pending)
        release.set()
        self.compare()
        self.assertEqual(self.game.finished_matches, ())
        self.assertEqual(self.saves.succeeded, 7)

    def test_manual_save_and_open_during_autosave(self):
        entered, release = self.hold_saves()
        self.start()
        self.end()
        self.wait(entered.is_set)
        self.assertTrue(self.window.open_kifu_action.isEnabled())
        self.manual(self.root / "manual.ki2")
        self.assertFalse(self.window.open_kifu_action.isEnabled())
        self.assertTrue(self.saves.manual_pending)
        release.set()
        self.compare()
        self.assertTrue((self.root / "manual.ki2").exists())
        self.assertTrue(self.window.open_kifu_action.isEnabled())
        self.assertEqual(self.saves.succeeded, 1)

    def test_cancelling_queued_manual_does_not_cancel_running_auto(self):
        entered, release = self.hold_saves()
        self.start()
        self.end()
        self.wait(entered.is_set)
        self.manual(self.root / "manual.ki2")
        self.actions._cancel_save()
        self.assertFalse(self.saves.manual_pending)
        release.set()
        self.compare()
        self.assertEqual(self.saves.succeeded, 1)
        self.assertFalse((self.root / "manual.ki2").exists())

    def test_exit_back_then_wait_saves_the_current_interruption(self):
        self.start(time_mode="main_time", main_time_min=1)
        game_id = self.match.match_id
        choice = self.confirm_exit("back")
        choice.assert_called_once()
        self.assertFalse(self.events)
        self.assertIsNotNone(self.match.match_clock.turn_started_at)
        self.assertFalse(self.match.is_ended())
        choice = self.confirm_exit("wait")
        choice.assert_called_once()
        self.wait(lambda: not self.window.isVisible())
        self.assertEqual(self.events[0].key[1], game_id)
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
        self.compare()

    def test_exit_failure_leaves_ended_match_and_can_retry(self):
        self.start(autosave=replace(self.options, directory=self.root / "not-found"))
        self.confirm_exit("wait")
        self.wait(lambda: self.window.exit_save_review)
        self.assertTrue(self.window.isVisible())
        self.assertTrue(self.match.is_ended())
        self.assertIsNone(self.match.match_clock.turn_started_at)
        self.assertTrue(self.saves.retry(self.events[-1].key, self.root))
        self.wait(lambda: not self.window.isVisible())
        self.compare()
        self.assertEqual(self.saves.succeeded, 1)

    def _exit_with_failed_manual_save(self, **settings):
        self.start(**settings)
        self.wait(lambda: self.match.state is GameState.WAIT_HUMAN)
        self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
        path = self.root / "missing-manual" / "first.ki2"
        entered, release = self.hold_saves(manual=True)
        self.wait(self.window.save_kifu_action.isEnabled)
        with patch.object(self.actions.dialogs, "choose_save", return_value=SaveChoice(str(path), Format.ENRICHED)):
            self.window.save_kifu_action.trigger()
        self.wait(entered.is_set)
        self.confirm_exit("wait").assert_called_once()
        release.set()
        self.wait(lambda: self.window.exit_save_review)
        self.assertFalse(path.exists())
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
        self.assertEqual(self.actions.exit_failed_plan.destination, path)
        return self.actions.exit_failed_plan

    def _retry_manual_from_details(self, path):
        button = self.window._autosave_details.manual_retry
        self.assertTrue(button.isVisible() and button.isEnabled())
        choice = SaveChoice(str(path), Format.ENRICHED) if path is not None else None
        with patch.object(self.actions.dialogs, "choose_save", return_value=choice) as chooser:
            button.click()
        chooser.assert_called_once()

    def _assert_exit_review_open(self):
        self.wait(lambda: not self.saves.busy and self.actions.saving is None)
        run_events_for(80)  # Let any scheduled close event run.
        self.assertTrue(self.window.isVisible())
        self.assertTrue(self.window.exit_save_review)
        self.assertTrue(self.window._autosave_details.isVisible())
        self.assertIs(self.match.result.reason, EndReason.INTERRUPTED)
        self.assertIsNone(self.match.match_clock.turn_started_at)

    def _assert_exit_clean(self):
        self.wait(lambda: not self.window.isVisible())
        self.wait(lambda: not any(t.name.startswith(("ki2-save", "ki2-replay")) for t in threads()))
        self.assertFalse(self.game._engines)
        self.assertFalse(self.saves.busy or self.actions.worker.busy or self.window._replay_preparation.busy)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_exit_manual_retry_cancel_before_publish_then_retry_success(self):
        worker = partial(AIWorker, arguments=("-u", str(FIXTURE), "hold"),
                         timeouts=EngineTimeouts(stop_ms=100, quit_ms=100))
        with patch("source.controller.game_controller.AIWorker", worker):
            original = self._exit_with_failed_manual_save(white_player="AI", white_engine_path=PYTHON)
        self.assertEqual(self.saves.succeeded, 1)
        auto_path = self.products[0][1].destination
        auto_bytes = auto_path.read_bytes()
        path = self.root / "cancelled.ki2"
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        check_target = writer.check_overwrite_target

        def hold_before_publish(plan):
            if plan.destination == path and any(self.root.glob(".roku-ki2-*.tmp")):
                entered.set()
                self.assertTrue(release.wait(6))
            check_target(plan)

        with patch.object(writer, "check_overwrite_target", hold_before_publish):
            self._retry_manual_from_details(path)
            self.wait(entered.is_set)
            self.window.replay_notice_button.click()
            release.set()
            self._assert_exit_review_open()
        self.assertIs(self.actions.exit_failed_plan, original)
        self.assertFalse(path.exists())
        self.assertFalse(list(self.root.rglob("*.tmp")))
        self.assertEqual(auto_path.read_bytes(), auto_bytes)
        self.assertIn("取り消しました", self.window.replay_notice_label.text())

        saved = self.root / "saved.ki2"
        with patch.object(self.actions.dialogs, "confirm", return_value=False) as confirm:
            self._retry_manual_from_details(saved)
            self._assert_exit_clean()
        confirm.assert_not_called()
        self.assertIsNone(self.actions.exit_failed_plan)
        self.assertEqual(load_ki2(saved).record, original.source.record)
        self.assertEqual(auto_path.read_bytes(), auto_bytes)
        self.compare()

    def test_exit_manual_retry_failure_updates_plan_and_keeps_original_record(self):
        original = self._exit_with_failed_manual_save()
        path = self.root / "missing-retry" / "retry.ki2"
        self._retry_manual_from_details(path)
        self._assert_exit_review_open()
        self.assertFalse(path.exists())
        self.assertEqual(self.actions.exit_failed_plan.destination, path)
        self.assertIs(self.actions.exit_failed_plan.source, original.source)
        self.assertTrue(self.window._autosave_details.manual_retry.isEnabled())

    def test_exit_manual_retry_destination_cancel_and_explicit_discard(self):
        original = self._exit_with_failed_manual_save()
        self._retry_manual_from_details(None)
        self._assert_exit_review_open()
        self.assertIs(self.actions.exit_failed_plan, original)
        with patch.object(self.actions.dialogs, "confirm", return_value=False) as confirm:
            self.window._autosave_details.leave.click()
            self._assert_exit_review_open()
        confirm.assert_called_once()
        self.assertEqual(confirm.call_args.args[2], "未保存を承認して終了")
        self.assertIs(self.actions.exit_failed_plan, original)
        self.assertTrue(self.window._autosave_details.manual_retry.isEnabled())

        with patch.object(self.actions.dialogs, "confirm", return_value=True) as confirm:
            self.window._autosave_details.leave.click()
            self._assert_exit_clean()
        confirm.assert_called_once()
        self.assertEqual(list(self.root.rglob("*.ki2")), [self.products[0][1].destination])
        self.compare()

    def test_exit_manual_retry_cancel_after_publish_stays_successful(self):
        original = self._exit_with_failed_manual_save()
        path = self.root / "published.ki2"
        published, release = Event(), Event()
        self.addCleanup(release.set)

        def hold_after_publish(plan, *, approval, cancelled):
            result = writer.save_ki2(plan, approval=approval, cancelled=cancelled)
            published.set()
            self.assertTrue(release.wait(6))
            self.assertTrue(cancelled())
            return result

        with patch("source.gui.kifu_save_worker.save_ki2", hold_after_publish):
            self._retry_manual_from_details(path)
            self.wait(published.is_set)
            self.assertIs(self.actions.exit_failed_plan, original)
            self.assertFalse(self.window._autosave_details.manual_retry.isEnabled())
            self.window.replay_notice_button.click()
            release.set()
            self._assert_exit_clean()
        self.assertIsNone(self.actions.exit_failed_plan)
        self.assertEqual(load_ki2(path).record, original.source.record)
        self.compare()

    def test_exit_manual_retry_discard_confirms_once_while_worker_stops(self):
        self._exit_with_failed_manual_save()
        path = self.root / "discarded.ki2"
        entered, release = self.hold_saves(manual=True)
        self._retry_manual_from_details(path)
        self.wait(entered.is_set)
        with patch.object(self.actions.dialogs, "confirm", return_value=True) as confirm:
            self.window._autosave_details.leave.click()
            run_events_for(120)  # The close timer may poll while cancellation is pending.
            self.assertTrue(self.window.isVisible())
            release.set()
            self._assert_exit_clean()
        confirm.assert_called_once()
        self.assertFalse(path.exists())
        self.compare()

    def test_exit_manual_retry_success_during_discard_prompt_continues_wait(self):
        original = self._exit_with_failed_manual_save()
        path = self.root / "saved-during-confirmation.ki2"
        entered, release = self.hold_saves(manual=True)
        self._retry_manual_from_details(path)
        self.wait(entered.is_set)

        def decline_after_save(*args):
            release.set()
            self.wait(lambda: not self.saves.busy and self.actions.saving is None)
            self.assertTrue(self.window.isVisible())
            return False

        with patch.object(self.actions.dialogs, "confirm", side_effect=decline_after_save) as confirm:
            self.window._autosave_details.leave.click()
            self._assert_exit_clean()
        confirm.assert_called_once()
        self.assertIsNone(self.actions.exit_failed_plan)
        self.assertEqual(load_ki2(path).record, original.source.record)
        self.compare()

    def test_exit_manual_retry_success_waits_for_other_unsaved_request(self):
        original = self._exit_with_failed_manual_save(autosave=replace(self.options, directory=self.root / "missing-auto"))
        self.assertEqual(self.saves.unsaved, 1)
        path = self.root / "manual.ki2"
        self._retry_manual_from_details(path)
        self._assert_exit_review_open()
        self.assertIsNone(self.actions.exit_failed_plan)
        details = self.window._autosave_details
        self.assertFalse(details.manual_retry.isVisible())
        self.assertEqual(self.saves.unsaved, 1)
        self.assertEqual(load_ki2(path).record, original.source.record)

        with patch("source.gui.autosave_status.KifuDialogs.choose_directory", return_value=self.root):
            details.retry_button.click()
        self._assert_exit_clean()
        self.assertEqual(self.saves.unsaved, 0)
        self.assertEqual(self.saves.succeeded, 1)
        self.compare()

    def test_exit_cancel_reports_waiting_and_keeps_published_file(self):
        self.start()
        self.end()
        self.compare()
        published = self.products[0][1].destination
        entered, release = self.hold_saves()
        self.start()
        self.end()
        self.wait(entered.is_set)
        self.start()
        choice = self.confirm_exit("cancel")
        self.assertIn("現在局も未保存", choice.call_args.args[0])
        release.set()
        self.wait(lambda: not self.window.isVisible())
        self.assertEqual(self.saves.cancelled, 2)
        self.assertTrue(published.exists())

    def test_queued_requests_keep_original_directory_and_current_controls(self):
        entered, release = self.hold_saves()
        other = self.root / "other"
        other.mkdir()
        self.start(black_name="旧局")
        self.end()
        self.wait(entered.is_set)
        self.start(autosave=replace(self.options, directory=other), black_name="次局")
        self.end()
        self.start(autosave=AutosaveSettings())
        self.assertIn("無効", self.window.autosave_status.text())
        self.assertIn("待機 1", self.window.autosave_status.text())
        release.set()
        self.compare()
        self.assertEqual([result.destination.parent for _, result in self.products], [self.root, other])
        self.assertFalse(self.match.is_ended())

    def test_publication_race_retries_but_permission_error_does_not(self):
        self.start()
        self.end()
        self.compare()
        folder = self.root / "race"
        folder.mkdir()
        event = self.events[0]
        file = next(autosave_destinations(event, folder))
        rename = writer.os.rename

        def racing(source, destination):
            if destination == file:
                destination.write_bytes(b"another process")
            return rename(source, destination)

        with patch.object(writer.os, "rename", side_effect=racing):
            result = save_autosave(event, folder, cancelled=None)
        self.assertNotEqual(file, result.destination)
        self.assertEqual(file.read_bytes(), b"another process")
        with patch.object(writer.os, "rename", side_effect=PermissionError) as blocked:
            with self.assertRaises(Ki2SaveError) as caught:
                save_autosave(event, folder, cancelled=None)
        blocked.assert_called_once()
        self.assertIs(caught.exception.kind, Error.PUBLISH)

    def test_open_and_replay_progress_are_independent_of_autosave_completion(self):
        self.start()
        self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
        self.end()
        self.compare()
        completed_file = self.products[0][1].destination
        entered, release = self.hold_saves()
        self.start()
        self.end()
        self.wait(entered.is_set)
        with patch.object(self.actions.dialogs, "choose_open", return_value=completed_file):
            self.assertTrue(self.actions.open())
        self.wait(lambda: self.window._replay is not None)
        self.window.seek_replay(1)
        replay = self.window._replay
        notice = self.window.replay_notice_label.text()
        release.set()
        self.compare()
        self.assertIs(self.window._replay, replay)
        self.assertEqual(self.window._replay.ply, 1)
        self.assertEqual(self.window.replay_notice_label.text(), notice)

    def test_manual_priority_is_followed_by_an_auto_turn(self):
        order = []
        entered = {kind: Event() for kind in ("auto", "manual")}
        release = {kind: Event() for kind in ("auto", "manual")}
        for gate in release.values():
            self.addCleanup(gate.set)

        def auto(event, directory, **kwargs):
            order.append(event.key[1])
            entered["auto"].set()
            assert release["auto"].wait(6)
            return save_autosave(event, directory, **kwargs)

        def manual(plan, **kwargs):
            order.append(plan.destination.stem)
            entered["manual"].set()
            assert release["manual"].wait(6)
            return writer.save_ki2(plan, **kwargs)

        with (patch("source.gui.kifu_save_worker.save_autosave", auto),
              patch("source.gui.kifu_save_worker.save_ki2", manual)):
            for _ in range(3):
                self.start()
                self.end()
            self.wait(entered["auto"].is_set)
            self.manual(self.root / "manual-first.ki2")
            self.assertFalse(self.actions.save())
            release["auto"].set()
            self.wait(entered["manual"].is_set)
            release["manual"].set()
            self.wait(lambda: not self.saves.manual_pending)
            self.manual(self.root / "manual-second.ki2")
            self.compare()
        ids = [event.key[1] for event in self.events]
        self.assertEqual(order, [ids[0], "manual-first", ids[1], "manual-second", ids[2]])

    def test_exit_confirmation_rechecks_natural_terminal_event(self):
        self.start()
        calls = []

        def choose(summary):
            calls.append(summary)
            if len(calls) == 1:
                self.end()
                return "cancel"
            return "back"

        with patch.object(self.actions.dialogs, "choose_exit", side_effect=choose):
            self.assertFalse(self.window.close())
        self.assertEqual(len(calls), 2)
        self.assertFalse(self.window._closing_window)
        self.assertEqual(self.saves.accepted, 1)
        self.compare()

    def test_exit_wait_with_only_auto_finishing_inside_confirmation(self):
        self.start()
        self.end()

        def complete_before_answer(_summary):
            self.wait(lambda: not self.saves.busy)
            return "wait"

        with patch.object(self.actions.dialogs, "choose_exit", side_effect=complete_before_answer):
            self.window.close()
        self.wait(lambda: not self.window.isVisible())
        self.assertEqual(self.saves.succeeded, 1)

    def test_backlogged_rematch_is_invalidated_by_undo_new_game_and_exit(self):
        for action in ("undo", "new", "exit"):
            with self.subTest(action=action):
                entered, release = Event(), Event()
                self.addCleanup(release.set)

                def blocked(*args, **kwargs):
                    entered.set()
                    assert release.wait(6)
                    return save_autosave(*args, **kwargs)

                with patch("source.gui.kifu_save_worker.save_autosave", blocked):
                    for _ in range(6):
                        self.start()
                        self.end()
                    self.wait(entered.is_set)
                    self.start(repetition_adjudication=Adjudication.RESTART, automatic_restart=True)
                    self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
                    self.match._adjudicate(EndReason.REPETITION, Adjudication.RESTART)
                    self.wait(lambda: self.game.rematch_held_for_autosave)
                    old = self.events[-1].captured
                    if action == "undo":
                        self.game.undo_move()
                        self.assertFalse(self.match.is_ended())
                        self.assertFalse(self.match.position.move_history)
                        self.start(autosave=AutosaveSettings())
                    elif action == "new":
                        self.start(autosave=AutosaveSettings())
                    else:
                        self.confirm_exit("wait")
                    self.assertFalse(self.game.rematch_pending)
                    release.set()
                    self.compare()
                self.assertEqual(self.game.finished_matches, ())
                self.assertTrue(any(event.captured is old for event, _ in self.products))

    def test_oversized_game_is_reported_without_starting_worker(self):
        series = parse_ki2(cycle_document(4)).record
        self.start(position=series.initial_position.to_position(keep_undo=False))
        for move in series.moves * 1251:
            self.assertTrue(self.match.position.do_move(move))
        self.end()
        self.assertEqual(self.saves.unaccepted, 1)
        self.assertEqual(self.events[-1].plies, 5004)
        self.assertIs(self.events[-1].error.kind, Error.LIMIT)
        self.assertFalse(self.saves.busy)
        self.assertIs(self.match.result.reason, EndReason.RESIGNATION)

    def test_declining_manual_rematch_capacity_warning_keeps_the_reservation(self):
        entered, release = self.hold_saves()
        for _ in range(8):
            self.start()
            self.end()
        self.wait(entered.is_set)
        self.start(repetition_adjudication=Adjudication.RESTART)
        self.match._adjudicate(EndReason.REPETITION, Adjudication.RESTART)
        # The ninth natural terminal is still recorded as unaccepted.
        self.assertEqual(self.saves.unaccepted, 1)
        with (patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as approve,
              patch.object(self.actions.dialogs, "confirm", return_value=False) as warning):
            self.wait(lambda: self.game.rematch_held_for_autosave)
            warning.assert_called_once()
            self.assertTrue(self.match.is_ended())
            release.set()
            self.wait(lambda: bool(self.game.finished_matches))
            self.assertEqual(approve.call_count, 2)
        self.compare()
