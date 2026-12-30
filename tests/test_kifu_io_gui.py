from dataclasses import replace
from functools import partial
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, enumerate as threads
from time import monotonic
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLineEdit

from qt_test_support import destroy_main_window, run_events_for
from source.controller.end_settings import Adjudication
from source.controller.match_controller import EndReason, GameState, MatchOutcome, MatchResult
from source.core.move import Move
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.gui.kifu_dialogs import SaveChoice, save_destination, suggested_filename
from source.gui.main_window import MainWindow
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, PlacementOutputFormat, save_ki2
from source.kifu.model import EngineIdentity, PlayerKind, RecordState
from source.kifu.placement_file import load_placement_file
from source.kifu.replay import prepare_replay
from test_ki2_reader import artificial_document, cycle_document, metadata, standard_document


ENRICHED = Ki2OutputFormat.ENRICHED
BASIC = Ki2OutputFormat.BASIC
CLOCK = {"time_mode": "increment", "main_time_min": 1, "increment_ms": 1000, "lose_on_time": True}
ENGINE = Path(__file__).with_name("fixtures") / "usi_engine.py"


class KifuIoGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.settings.setValue("kifu/openDirectory", str(self.root))
        self.settings.setValue("kifu/saveDirectory", str(self.root))
        self.window = MainWindow(kifu_settings=self.settings)
        self.addCleanup(destroy_main_window, self.window)
        self.addCleanup(self.close)
        self.window.show()
        self.app.processEvents()
        self.actions = self.window.file_actions
        self.dialogs = self.actions.dialogs
        self.game = self.window.controller
        self.match = self.game.match_controller

    def wait(self, condition, limit=6):
        deadline = monotonic() + limit
        while monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            run_events_for(4)
        self.fail("Timed out waiting for Qt")

    def close(self):
        with patch.object(self.window.file_actions.dialogs, "choose_exit", return_value="cancel"):
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and not self.window.file_actions.worker.busy
                      and not self.window._replay_preparation.busy)

    def write(self, name="input.KI2", text=None):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((text or standard_document(moves="▲６四歩 △１三歩")).encode("cp932"))
        return path

    def battle(self, text=None, settings=None):
        position = parse_ki2(text or standard_document()).record.initial_position.to_position()
        self.game._request_new_game(settings or CLOCK, position)
        return position

    def open_file(self, path, *, wait=True):
        with patch.object(self.dialogs, "choose_open", return_value=path):
            self.window.open_kifu_action.trigger()
        if wait:
            self.wait(lambda: self.window.replay_source() is not None
                      and self.window.replay_source().file_source.path == path)

    def begin_save(self, path, *, mode=ENRICHED, accept=True):
        with patch.object(self.dialogs, "choose_save", return_value=SaveChoice(str(path), mode)), patch.object(
            self.dialogs, "confirm", return_value=accept,
        ):
            return self.actions.save()

    def finish_save(self):
        self.wait(lambda: self.actions.saving is None and not self.actions.worker.busy)

    def gated_save(self, target, operation=None):
        entered, release = Event(), Event()
        self.addCleanup(release.set)

        def gated(plan, **kwargs):
            entered.set()
            assert release.wait(5)
            return (operation or save_ki2)(plan, **kwargs)

        with patch("source.gui.kifu_save_worker.save_ki2", new=gated):
            self.assertTrue(self.begin_save(target))
            self.wait(entered.is_set)
        return release

    def test_boot_availability_and_real_keyboard_shortcuts_with_dialog_adapters(self):
        w = self.window
        self.assertTrue(w.open_kifu_action.isEnabled())
        self.assertTrue(w.save_kifu_action.isEnabled())
        initial = self.root / "initial.rrkifu"
        w.activateWindow()
        with patch.object(self.dialogs, "choose_save", return_value=SaveChoice(str(initial), PlacementOutputFormat.JSON)) as dialog:
            QTest.keyClick(w, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            self.finish_save()
            self.assertTrue(dialog.call_args.kwargs["placement_only"])
        self.assertEqual(load_placement_file(initial).record.placement.plies, 0)
        self.assertIsNone(load_placement_file(initial).record.started_at)
        path = self.write()
        w.activateWindow()
        with patch.object(self.dialogs, "choose_open", return_value=path) as dialog:
            QTest.keyClick(w, Qt.Key.Key_O, Qt.KeyboardModifier.ControlModifier)
            self.wait(lambda: w.replay_source() is not None)
            dialog.assert_called_once()
        self.assertEqual(w._replay.ply, 0)
        self.assertTrue(w.save_kifu_action.isEnabled())
        out = self.root / "shortcuts.ki2"
        with patch.object(self.dialogs, "choose_save", return_value=SaveChoice(str(out), ENRICHED)) as dialog:
            QTest.keyClick(w, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            self.wait(out.exists)
            self.finish_save()
            dialog.assert_called_once()

    def test_name_and_extension_rules(self):
        for bad in ("", "CON", "NUL.txt", "LPT1.ki2", "sample.txt", ".KI2",
                    "a?.ki2", "trailing.", "trailing ", "a" * 256 + ".ki2"):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                save_destination(str(self.root / bad) if bad else "")
        self.assertEqual(save_destination(str(self.root / "no_ext")).name, "no_ext.ki2")
        self.assertEqual(save_destination(str(self.root / "keep.KI2")).name, "keep.KI2")
        self.assertEqual(suggested_filename(None, source=Path("original.KI2")), "original-copy.ki2")
        generated = suggested_filename(None, "a:/b" * 150)
        self.assertLess(len(generated.encode("utf-16-le")), 255)
        self.assertNotIn(":", generated)

    def test_actual_qt_save_dialog_and_timer_timeout_during_dialog(self):
        self.battle()
        target = self.root / "expired"
        seen = []

        def expire():
            dialog = self.app.activeModalWidget()
            seen.append(isinstance(dialog, QFileDialog))
            self.game.match_clock.turn_started_at -= 120

        def accept():
            dialog = self.app.activeModalWidget()
            seen.append(dialog.testOption(QFileDialog.Option.DontUseNativeDialog))
            seen.append(dialog.testOption(QFileDialog.Option.DontConfirmOverwrite))
            seen.append(self.match.is_ended())
            dialog.findChild(QLineEdit, "fileNameEdit").setText(target.name)
            dialog.accept()

        QTimer.singleShot(30, expire)
        QTimer.singleShot(330, accept)
        self.assertTrue(self.actions.save())
        self.finish_save()
        self.assertEqual(seen, [True, True, True, True])
        self.assertTrue(target.with_suffix(".ki2").exists(), self.window.replay_notice_label.text())
        result = load_ki2(target.with_suffix(".ki2")).record
        self.assertEqual(result.plies, 0)
        self.assertEqual(result.result.reason.value, "timeout")

    def test_actual_qt_selects_basic_filter_and_layout_fits_minimum(self):
        self.battle()
        target = self.root / "basic.KI2"

        def choose():
            dialog = self.app.activeModalWidget()
            dialog.selectNameFilter("基本KI2 (*.ki2 *.KI2)")
            dialog.findChild(QLineEdit, "fileNameEdit").setText(target.name)
            dialog.accept()

        self.window.resize(813, 340)
        QTimer.singleShot(0, choose)
        release = Event()
        self.addCleanup(release.set)

        def blocked(plan, **kwargs):
            assert release.wait(5)
            return save_ki2(plan, **kwargs)

        with patch.object(self.dialogs, "confirm", return_value=True), patch(
            "source.gui.kifu_save_worker.save_ki2", new=blocked,
        ):
            self.assertTrue(self.actions.save())
        self.window.resize(1, 1)
        self.app.processEvents()
        self.assertTrue(self.window.replay_notice_progress.isVisible())
        self.assertTrue(self.window.replay_notice.rect().contains(self.window.replay_notice_button.geometry()))
        self.assertLessEqual(self.window.width(), 813)
        self.assertGreaterEqual(self.window.height(), self.window.minimumSizeHint().height())
        release.set()
        self.finish_save()
        self.assertIsNone(load_ki2(target).record.metadata)

    def test_save_dialog_includes_latest_committed_moves_and_end_state(self):
        self.battle()
        target = self.root / "updated.KI2"

        def choose(*args, **kwargs):
            self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
            self.game.interrupt_match()
            return SaveChoice(str(target), ENRICHED)

        with patch.object(self.dialogs, "choose_save", side_effect=choose):
            self.assertTrue(self.actions.save())
        self.finish_save()
        saved = load_ki2(target).record
        self.assertEqual(saved.moves, (Move("6e", "6d"),))
        self.assertIs(saved.result.state, RecordState.INTERRUPTED)
        self.assertIn("取得時 1手", self.window.replay_notice_label.text())

    def test_promotion_selection_saves_only_confirmed_position(self):
        self.battle(artificial_document({"2c": "P"}))
        self.game.handle_square_clicked("2c")
        self.game.handle_square_clicked("2b")
        self.assertTrue(self.window.promotion_widget.isVisible())
        target = self.root / "selection.ki2"
        self.assertTrue(self.begin_save(target))
        self.finish_save()
        saved = load_ki2(target).record
        self.assertEqual(saved.plies, 0)
        self.assertEqual(self.match.position.get_piece_at("2c"), "P")
        self.assertTrue(self.window.promotion_widget.isVisible())

    def test_wait_ai_and_stable_reaping_can_save_without_starting_another_search(self):
        wk = partial(AIWorker, arguments=("-u", str(ENGINE), "hold"),
                     timeouts=EngineTimeouts(stop_ms=100, quit_ms=100, startup_ms=2000))
        with patch("source.controller.game_controller.AIWorker", wk):
            self.battle(settings={**CLOCK, "black_player": "AI", "black_engine_path": sys.executable})
            self.assertFalse(self.actions.save())
            self.wait(lambda: self.match.state is GameState.WAIT_AI)
            request, clock = self.match._active_search, self.match.match_clock.turn_started_at
            destination = self.root / "search.ki2"
            self.assertTrue(self.begin_save(destination))
            self.finish_save()
            self.assertIs(self.match._active_search, request)
            self.assertEqual(self.match.match_clock.turn_started_at, clock)
            self.assertEqual(load_ki2(destination).record.plies, 0)
            self.game.interrupt_match()
            self.assertTrue(self.game._engines)
            self.assertIsNone(self.actions.save_unavailable())
            self.assertFalse(self.window.open_kifu_action.isEnabled())
            old = self.root / "reaping.ki2"
            self.assertTrue(self.begin_save(old))
            self.finish_save()
            self.assertIs(load_ki2(old).record.result.state, RecordState.INTERRUPTED)

    def test_stable_scheduled_rematch_can_save_and_switch_during_dialog_aborts(self):
        self.battle()
        self.game._confirm_rematch = lambda *_: True
        result = MatchResult(MatchOutcome.DRAW, EndReason.REPETITION, adjudication=Adjudication.RESTART)
        self.match._end_game(result)
        self.assertTrue(self.game.rematch_pending)
        self.assertIsNone(self.actions.save_unavailable())
        old = self.root / "old.ki2"
        self.assertTrue(self.begin_save(old))
        self.finish_save()
        self.assertEqual(load_ki2(old).record.result.reason.value, "repetition")
        self.battle()
        self.match._end_game(result)
        previous = self.match.match_id
        out = self.root / "wrong.ki2"

        def choose(*args, **kwargs):
            self.wait(lambda: self.match.match_id != previous)
            return SaveChoice(str(out), ENRICHED)

        with patch.object(self.dialogs, "choose_save", side_effect=choose):
            self.assertFalse(self.actions.save())
        self.assertIn("保存対象が変わりました", self.window.replay_notice_label.text())
        self.assertFalse(out.exists())

    def test_successful_undo_rejects_target_but_failed_undo_and_selection_do_not(self):
        self.battle()
        target = self.root / "undo.ki2"

        def failed_undo(*args, **kwargs):
            self.game.undo_move()
            self.game.handle_square_clicked("6e")
            return SaveChoice(str(target), ENRICHED)

        with patch.object(self.dialogs, "choose_save", side_effect=failed_undo):
            self.assertTrue(self.actions.save())
        self.finish_save()
        self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
        identity = self.game.save_identity

        def completed_undo(*args, **kwargs):
            self.game.undo_move()
            self.assertEqual(self.game.save_identity[:2], identity[:2])
            self.assertNotEqual(self.game.save_identity[2], identity[2])
            return SaveChoice(str(target), ENRICHED)

        with patch.object(self.dialogs, "choose_save", side_effect=completed_undo):
            self.assertFalse(self.actions.save())
        self.assertIn("保存対象が変わりました", self.window.replay_notice_label.text())

    def test_switch_from_read_view_during_destination_selection_refuses_wrong_source(self):
        path = self.write()
        self.open_file(path)
        destination = self.root / "unintended.ki2"

        def choose(*args, **kwargs):
            self.window.leave_replay()
            return SaveChoice(str(destination), ENRICHED)

        with patch.object(self.dialogs, "choose_save", side_effect=choose):
            self.assertFalse(self.actions.save())
        self.assertFalse(destination.exists())
        self.assertIn("保存対象が変わりました", self.window.replay_notice_label.text())

    def test_save_snapshot_survives_move_undo_and_new_game_after_capture(self):
        self.battle()
        self.assertTrue(self.game.submit_human_move(Move("6e", "6d")))
        path = self.root / "frozen.ki2"
        release = self.gated_save(path)
        self.assertFalse(self.window.save_kifu_action.isEnabled())
        self.assertFalse(self.window.open_kifu_action.isEnabled())
        self.assertFalse(self.actions.open())
        self.assertTrue(self.game.submit_human_move(Move("1b", "1c")))
        self.game.undo_move()
        self.game.undo_move()
        self.game.new_game_from_settings(CLOCK)
        release.set()
        self.finish_save()
        self.assertEqual(load_ki2(path).record.moves, (Move("6e", "6d"),))
        self.assertIn("取得時 1手", self.window.replay_notice_label.text())
        self.assertEqual(self.match.position.phase, "配置")

    def test_capture_is_not_repeated_during_overwrite_and_omission_prompts(self):
        self.battle()
        out = self.root / "replacement.ki2"
        out.write_bytes(b"old")
        confirmations = []
        first_id = self.match.match_id

        def confirm(title, summary, action):
            confirmations.append((title, summary))
            if len(confirmations) == 1:
                self.game.new_game_from_settings(CLOCK)
                self.assertNotEqual(first_id, self.match.match_id)
            return True

        with patch.object(self.dialogs, "choose_save", return_value=SaveChoice(str(out), BASIC)), patch.object(
            self.dialogs, "confirm", side_effect=confirm,
        ), patch.object(self.game, "capture_match_record", wraps=self.game.capture_match_record) as capture:
            self.assertTrue(self.actions.save())
            self.finish_save()
            capture.assert_called_once()
        self.assertEqual([row[0] for row in confirmations], ["棋譜の情報省略", "上書きの確認"])
        self.assertIn("時計設定", confirmations[0][1])
        self.assertEqual(load_ki2(out).record.plies, 0)

    def test_open_preview_and_save_full_record_in_both_formats(self):
        path = self.write()
        self.open_file(path)
        source = self.window.replay_source()
        self.window.seek_replay(1)
        for mode in (BASIC, ENRICHED):
            out = self.root / f"whole-{mode.value}.ki2"
            self.assertTrue(self.begin_save(out, mode=mode))
            self.finish_save()
            copied = load_ki2(out)
            self.assertEqual(copied.record.moves, source.record.moves)
            self.assertEqual(copied.facts, source.facts)
            self.assertEqual(self.window._replay.ply, 1)
            self.assertIs(self.window.replay_source(), source)

    def test_original_overwrite_confirmation_and_external_edit(self):
        path = self.write()
        self.open_file(path)
        initial = path.read_bytes()
        with patch.object(self.dialogs, "choose_save", return_value=SaveChoice(str(path), ENRICHED)), patch.object(
            self.dialogs, "confirm", return_value=False,
        ) as confirm:
            self.assertFalse(self.actions.save())
            self.assertIn("元の棋譜を置き換え", confirm.call_args.args[1])
        self.assertEqual(path.read_bytes(), initial)
        path.write_bytes(b"external contents")
        self.assertFalse(self.begin_save(path))
        self.assertIn("別名", self.window.replay_notice_label.text())
        self.assertEqual(path.read_bytes(), b"external contents")

    def test_restricted_source_offers_basic_new_output_only(self):
        path = self.write(text=standard_document(metadata=metadata({"extras": {"future": 1}})))
        self.open_file(path)
        self.assertIn("再保存制限", self.window.replay_notice_label.text())
        self.assertFalse(self.begin_save(path, mode=BASIC))
        new = self.root / "new.ki2"
        self.assertFalse(self.begin_save(new, mode=BASIC, accept=False))
        with patch.object(self.dialogs, "choose_save", return_value=SaveChoice(str(new), BASIC)) as choose, patch.object(
            self.dialogs, "confirm", return_value=True,
        ) as confirm:
            self.assertTrue(self.actions.save())
            self.assertTrue(choose.call_args.kwargs["basic_only"])
            self.assertIn("未解釈の追加情報", confirm.call_args.args[1])
        self.finish_save()
        self.assertTrue(new.exists())
        self.assertFalse(load_ki2(path).can_resave)

    def test_basic_fallback_requires_explicit_choice_and_keeps_captured_source(self):
        loaded = parse_ki2(standard_document())
        large = replace(loaded, record=replace(loaded.record, black=replace(
            loaded.record.black, kind=PlayerKind.AI, engine=EngineIdentity(name="x" * 17000),
        )))
        self.assertTrue(self.window.request_replay(large))
        self.wait(lambda: self.window.replay_source() is large)
        out = self.root / "oversize.ki2"
        self.assertTrue(self.begin_save(out))
        self.finish_save()
        self.assertFalse(out.exists())
        self.assertEqual(self.window.replay_notice_button.text(), "基本KI2を選ぶ")
        basic = self.root / "basic.ki2"
        with patch.object(self.dialogs, "choose_save", return_value=SaveChoice(str(basic), BASIC)), patch.object(
            self.dialogs, "confirm", return_value=True,
        ) as confirm:
            self.window.replay_notice_button.click()
            self.assertIn("エンジン情報", confirm.call_args.args[1])
        self.finish_save()
        self.assertIs(self.window.replay_source(), large)
        self.assertIsNone(load_ki2(basic).record.black.engine)

    def test_bad_read_keeps_old_view_and_last_success_directory(self):
        good = self.write("good/input.KI2")
        bad = self.write("bad/error.ki2")
        bad.write_bytes(b"\x81")
        self.open_file(good)
        before = self.window.replay_source()
        self.window.seek_replay(1)
        self.open_file(bad, wait=False)
        self.wait(lambda: self.window._replay_request is None)
        self.assertIn("CP932", self.window.replay_notice_label.text())
        self.assertTrue(self.window.replay_notice_detail_button.isVisible())
        self.assertIs(self.window.replay_source(), before)
        self.assertEqual(self.window._replay.ply, 1)
        self.assertEqual(self.dialogs.directory("open"), good.parent)

    def test_qsettings_separate_and_persistent_success_paths(self):
        source = self.write("opened/input.KI2")
        self.open_file(source)
        saved = self.root / "saved" / "out.ki2"
        saved.parent.mkdir()
        self.assertTrue(self.begin_save(saved))
        self.finish_save()
        self.settings.sync()
        persisted = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        self.assertEqual(persisted.value("kifu/openDirectory"), str(source.parent))
        self.assertEqual(persisted.value("kifu/saveDirectory"), str(saved.parent))
        invalid = self.root / "does-not-exist" / "out.ki2"
        self.assertTrue(self.begin_save(invalid))
        self.finish_save()
        self.assertEqual(self.dialogs.directory("save"), saved.parent)

    def test_open_dialog_holds_prior_result_and_resumes_it_on_cancel(self):
        first = self.write("first.ki2")
        ready = prepare_replay(load_ki2(first))
        gate = Event()
        self.addCleanup(gate.set)

        def work(*args):
            assert gate.wait(5)
            return ready

        def cancel_dialog():
            gate.set()
            self.wait(lambda: self.window._deferred_replay is not None)
            self.assertIsNone(self.window.replay_source())
            return None

        with patch("source.gui.replay_preparation._load_and_prepare", new=work):
            self.open_file(first, wait=False)
            with patch.object(self.dialogs, "choose_open", side_effect=cancel_dialog):
                self.assertFalse(self.actions.open())
        self.assertIs(self.window.replay_source(), ready.source)

    def test_open_dialog_replaces_deferred_result_and_rejects_old_id(self):
        first = self.write("first.ki2")
        second = self.write("second.ki2", standard_document(moves="▲５四歩"))
        ready = prepare_replay(load_ki2(first))
        gate = Event()
        self.addCleanup(gate.set)

        def work(path, cancelled):
            if path == first:
                assert gate.wait(5)
                return ready
            return prepare_replay(load_ki2(path))

        def replace_dialog():
            gate.set()
            self.wait(lambda: self.window._deferred_replay is not None)
            return second

        with patch("source.gui.replay_preparation._load_and_prepare", new=work):
            self.open_file(first, wait=False)
            old = self.window._replay_request.number
            with patch.object(self.dialogs, "choose_open", side_effect=replace_dialog):
                self.assertTrue(self.actions.open())
            self.window._on_replay_prepared(old, ready, None)
            self.wait(lambda: self.window.replay_source() is not None)
        self.assertEqual(self.window.replay_source().file_source.path, second)

    def test_cancelled_read_keeps_view_and_ply(self):
        old = self.write("old.ki2")
        next_path = self.write("next.ki2")
        self.open_file(old)
        self.window.seek_replay(1)
        before = self.window.replay_source()
        gate = Event()
        self.addCleanup(gate.set)

        def pending(path, cancelled):
            assert gate.wait(5)
            return prepare_replay(load_ki2(path))

        with patch("source.gui.replay_preparation._load_and_prepare", new=pending):
            self.open_file(next_path, wait=False)
            self.window.replay_notice_button.click()
            gate.set()
            self.wait(lambda: not self.window._replay_preparation.busy)
        self.assertIs(self.window.replay_source(), before)
        self.assertEqual(self.window._replay.ply, 1)

    def test_only_latest_pending_file_request_is_prepared(self):
        paths = [self.write(f"{n}.ki2") for n in range(3)]
        started, release = Event(), Event()
        self.addCleanup(release.set)
        calls = []

        def work(path, cancelled):
            calls.append(path)
            if path == paths[0]:
                started.set()
                assert release.wait(5)
                assert cancelled.is_set()
            return prepare_replay(load_ki2(path))

        with patch("source.gui.replay_preparation._load_and_prepare", new=work):
            self.open_file(paths[0], wait=False)
            self.wait(started.is_set)
            self.open_file(paths[1], wait=False)
            self.open_file(paths[2], wait=False)
            self.assertEqual(calls, paths[:1])
            release.set()
            self.wait(lambda: self.window.replay_source() is not None)
        self.assertEqual(calls, [paths[0], paths[2]])
        self.assertEqual(self.window.replay_source().file_source.path, paths[2])

    def test_new_game_after_read_request_rejects_pending_display(self):
        source = self.write()
        gate = Event()
        self.addCleanup(gate.set)

        def pending(path, cancelled):
            assert gate.wait(5)
            return prepare_replay(load_ki2(path))

        with patch("source.gui.replay_preparation._load_and_prepare", new=pending):
            self.open_file(source, wait=False)
            with patch.object(self.window.match_setting_dialog, "exec", return_value=1), patch.object(
                self.window.match_setting_dialog, "get_settings", return_value=CLOCK,
            ):
                self.window._on_match_clicked()
            gate.set()
            self.wait(lambda: not self.window._replay_preparation.busy)
        self.assertIsNone(self.window.replay_source())
        self.assertIsNotNone(self.match.started_at)

    def test_5004_ply_live_record_is_rejected_without_creating_file(self):
        position = self.battle(cycle_document(0))
        cycle = parse_ki2(cycle_document(4)).record.moves
        position._keep_undo = False
        for move in cycle * 1251:
            self.assertTrue(position.do_move(move))
        path = self.root / "too-long.ki2"
        self.assertTrue(self.begin_save(path))
        self.finish_save()
        self.assertFalse(path.exists())
        self.assertIn("最大5000手", self.window.replay_notice_label.text())
        self.assertEqual(len(position.move_history), 5004)

    def test_wait_for_save_success_closes_and_back_retains_save(self):
        self.battle()
        path = self.root / "wait.ki2"
        release = self.gated_save(path)
        with patch.object(self.dialogs, "choose_exit", return_value="back") as choice:
            self.assertFalse(self.window.close())
            choice.assert_called_once()
        self.assertIsNotNone(self.actions.saving)
        with patch.object(self.dialogs, "choose_exit", return_value="wait") as choice:
            self.assertFalse(self.window.close())
            self.assertFalse(self.window.close())
            choice.assert_called_once()
            self.assertTrue(self.window.clock_timer.isActive())
        release.set()
        self.wait(lambda: not self.window.isVisible())
        self.assertTrue(path.exists())

    def test_wait_for_save_failure_keeps_window_clock_and_match(self):
        self.battle()
        original = self.match.match_id

        def fail(plan, **kwargs):
            raise Ki2SaveError(Ki2SaveErrorKind.WRITE, "write", "模擬書き込み失敗")

        release = self.gated_save(self.root / "failed.ki2", fail)
        with patch.object(self.dialogs, "choose_exit", return_value="wait"):
            self.assertFalse(self.window.close())
        release.set()
        self.finish_save()
        self.assertTrue(self.window.isVisible())
        self.assertTrue(self.window.clock_timer.isActive())
        self.assertEqual(self.match.match_id, original)
        self.assertIn("模擬書き込み失敗", self.window.replay_notice_label.text())

    def test_cancel_and_exit_after_publication_retains_file_and_success_directory(self):
        self.battle()
        path = self.root / "done" / "published.ki2"
        path.parent.mkdir()
        entered, release = Event(), Event()
        self.addCleanup(release.set)

        def publish_then_hold(plan, **kwargs):
            result = save_ki2(plan, **kwargs)
            entered.set()
            assert release.wait(5)
            return result

        with patch("source.gui.kifu_save_worker.save_ki2", new=publish_then_hold):
            self.assertTrue(self.begin_save(path))
            self.wait(entered.is_set)
            with patch.object(self.dialogs, "choose_exit", return_value="cancel"):
                self.assertFalse(self.window.close())
            release.set()
            self.wait(lambda: not self.window.isVisible())
        self.assertTrue(path.is_file())
        self.assertEqual(self.settings.value("kifu/saveDirectory"), str(path.parent))
        self.wait(lambda: not any(t.name.startswith("ki2-save") for t in threads()))

    def test_exit_cancels_save_before_publication_and_reaps_ai(self):
        worker = partial(AIWorker, arguments=("-u", str(ENGINE), "hold"),
                         timeouts=EngineTimeouts(stop_ms=100, quit_ms=100, startup_ms=2000))
        with patch("source.controller.game_controller.AIWorker", worker):
            self.battle(settings={**CLOCK, "black_player": "AI", "black_engine_path": sys.executable})
            self.wait(lambda: self.match.state is GameState.WAIT_AI)
            path = self.root / "cancelled.ki2"
            release = self.gated_save(path)
            with patch.object(self.dialogs, "choose_exit", return_value="cancel"):
                self.assertFalse(self.window.close())
            release.set()
            self.wait(lambda: not self.window.isVisible())
        self.assertFalse(path.exists())
        self.assertEqual(self.dialogs.directory("save"), self.root)
        self.assertFalse(self.game._engines)
        self.assertFalse(self.actions.worker.busy)
