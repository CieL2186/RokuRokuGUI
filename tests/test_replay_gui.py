from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path
import gc
import sys
from threading import Event, current_thread, enumerate as running_threads
import time
import unittest
from unittest.mock import patch
import weakref

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from qt_test_support import destroy_main_window, run_events_for
from source.controller.end_settings import Adjudication
from source.controller.match_controller import EndReason, GameState, MatchOutcome, MatchResult, SearchRequest
from source.core.move import Move
from source.core.position import Position
from source.engine.ai_worker import AIWorker, EngineTimeouts
from source.gui.main_window import MainWindow
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind
from source.kifu.ki2_reader import parse_ki2
from source.kifu.ki2_writer import Ki2SavePlan
from source.kifu.replay import ReplayCancelled, prepare_replay
from test_ki2_reader import artificial_document, cycle_document, metadata, standard_document


CLOCK = {"time_mode": "increment", "main_time_min": 1, "increment_ms": 5000, "lose_on_time": True}
ENGINE = Path(__file__).with_name("fixtures") / "usi_engine.py"


class ReplayGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()
        self.addCleanup(destroy_main_window, self.window)
        self.window.show()
        self.controller = self.window.controller
        self.match = self.controller.match_controller
        self.loaded = parse_ki2(standard_document(moves="▲６四歩 △１三歩", result="まで2手で先手の勝ち"))
        self.addCleanup(self.close_window)

    def wait(self, condition):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            run_events_for(5)
        self.fail("Timed out waiting for Qt")

    def close_window(self):
        self.window.close()
        self.wait(lambda: not self.window.isVisible() and not self.window._replay_preparation.busy)

    def open_loaded(self, source=None):
        source = self.loaded if source is None else source
        self.assertTrue(self.window.request_replay(source))
        self.wait(lambda: self.window.replay_source() is source)
        return self.window._replay

    def end_match(self, *, moves=True):
        self.controller._request_new_game(CLOCK, self.loaded.record.initial_position.to_position())
        if moves:
            for move in self.loaded.record.moves:
                self.assertTrue(self.controller.submit_human_move(move))
        self.controller.interrupt_match()
        self.assertTrue(self.match.is_ended())

    def place_all(self):
        for file, piece in zip("654321", "KGSNLR", strict=True):
            self.assertTrue(self.controller.submit_human_move(Move(None, file + "f", drop_piece=piece)))
            self.assertTrue(self.controller.submit_human_move(Move(None, file + "a", drop_piece=piece)))

    def live_snapshot(self):
        match, clock = self.match, self.controller.match_clock
        return (id(match.position), match.position.repetition_key(), tuple(match.position.move_history),
                deepcopy(match.position._undo_stack), deepcopy(match.repetition_history._entries),
                deepcopy(match._clock_history),
                (id(clock), clock.snapshot_remaining(), clock.current_side, clock.turn_started_at) if clock else None,
                match.result, match.state, self.controller.replay_identity, self.controller.finished_matches,
                match._active_search, match.started_at)

    def test_pristine_boot_loads_and_initial_controls_are_correct(self):
        before = self.live_snapshot()
        self.assertIs(self.match.state, GameState.WAIT_HUMAN)
        session = self.open_loaded()
        self.assertEqual(self.live_snapshot(), before)
        self.assertEqual(session.ply, 0)
        panel = self.window.replay_panel
        self.assertFalse(panel.first_button.isEnabled())
        self.assertFalse(panel.back_button.isEnabled())
        self.assertTrue(panel.next_button.isEnabled())
        self.assertTrue(panel.last_button.isEnabled())
        self.assertIn("0 / 2手", panel.turn_label.text())
        self.assertIn("先手勝ち", panel.result_label.text())
        self.assertFalse(self.window.clock_timer.isActive())

    def test_started_placement_with_no_history_and_boot_selection_are_rejected(self):
        self.controller.select_hand_piece("black", "K")
        self.assertFalse(self.window.request_replay(self.loaded))
        self.controller.handle_square_clicked("6f")
        self.controller.undo_move()
        self.assertFalse(self.match.position.move_history)
        self.assertIsNotNone(self.match.started_at)
        self.assertFalse(self.window.request_replay(self.loaded))
        self.controller.new_game_from_settings(CLOCK)
        self.assertFalse(self.match.position.move_history)
        self.assertFalse(self.window.request_replay(self.loaded))

    def test_active_battle_and_pending_promotion_are_rejected(self):
        loaded = parse_ki2(artificial_document({"2c": "P"}))
        self.controller._request_new_game(CLOCK, loaded.record.initial_position.to_position())
        self.assertFalse(self.window.request_replay(self.loaded))
        self.controller.handle_square_clicked("2c")
        self.controller.handle_square_clicked("2b")
        self.assertTrue(self.window.promotion_widget.isVisible())
        self.assertFalse(self.window.request_replay(self.loaded))
        self.assertTrue(self.window.promotion_widget.isVisible())

    def test_current_finished_opens_last_and_restore_keeps_list_selection_clock_and_undo(self):
        self.end_match()
        board = self.window.board_widget
        live_list = self.window.move_list_widget
        live_list.setCurrentRow(0)
        original_scroll = live_list.verticalScrollBar().value()
        before = self.live_snapshot()
        self.window._update_clock_label()
        clock_text = self.window.clock_label.text()
        last = board.last_move
        self.assertTrue(self.window.request_current_replay())
        self.wait(lambda: self.window.replay_source() is not None)
        self.assertEqual(self.window._replay.ply, 2)
        self.assertEqual(board.last_move, last)
        self.window.seek_replay(0)
        self.window.flip_board_action.setChecked(True)
        self.window.replay_panel.return_button.click()
        self.assertEqual(self.live_snapshot(), before)
        self.assertIsNone(self.window.replay_source())
        self.assertIs(self.window.board_widget, board)
        self.assertIs(self.window.move_list_widget, live_list)
        self.assertEqual((live_list.count(), live_list.currentRow(), live_list.verticalScrollBar().value()),
                         (2, 0, original_scroll))
        self.assertEqual(self.window.clock_label.text(), clock_text)
        self.assertTrue(self.window.clock_timer.isActive())
        self.assertTrue(board.is_flipped())
        self.assertEqual(board.last_move, last)
        self.window.undo_button.click()
        self.assertFalse(self.match.is_ended())
        self.assertEqual(len(self.match.position.move_history), 1)

    def test_incomplete_ended_match_rejects_current_and_allows_loaded(self):
        self.controller._request_new_game(CLOCK, Position())
        self.controller.interrupt_match()
        self.assertFalse(self.window.request_current_replay())
        self.assertIn("配置手順を取得できない", self.window.replay_notice_label.text())
        self.open_loaded()

    def test_capture_busy_is_reported_and_zero_ply_current_is_supported(self):
        self.end_match(moves=False)
        error = Ki2SaveError(Ki2SaveErrorKind.CAPTURE_BUSY, "capture", "局面取得を待ってください。")
        with patch.object(self.controller, "capture_match_record", side_effect=error):
            self.assertFalse(self.window.request_current_replay())
        self.assertIn("局面取得を待って", self.window.replay_notice_label.text())
        self.assertTrue(self.window.request_current_replay())
        self.wait(lambda: self.window.replay_source() is not None)
        session = self.window._replay
        self.assertEqual((session.ply, session.total_plies), (0, 0))
        self.assertIsNone(self.window.board_widget.last_move)
        panel = self.window.replay_panel
        self.assertTrue(all(not b.isEnabled() for b in (
            panel.first_button, panel.back_button, panel.next_button, panel.last_button,
        )))

    def test_timeout_result_and_end_clock_remain_anchored_to_end(self):
        self.controller._request_new_game(CLOCK, self.loaded.record.initial_position.to_position())
        self.assertTrue(self.controller.submit_human_move(self.loaded.record.moves[0]))
        clock = self.controller.match_clock
        clock.turn_started_at -= 120
        self.assertTrue(self.controller.check_timeout())
        before = self.live_snapshot()
        self.assertTrue(self.window.request_current_replay())
        self.wait(lambda: self.window.replay_source() is not None)
        self.assertEqual(self.window._replay.ply, 1)
        self.assertIs(self.match.result.reason, EndReason.TIMEOUT)
        self.window.seek_replay(0)
        self.assertIn("先手勝ち", self.window.replay_panel.result_label.text())
        self.assertIn("0 / 1手", self.window.replay_panel.turn_label.text())
        self.assertEqual(self.live_snapshot(), before)

    def test_real_placement_boundary_preserves_last_placement_and_old_series_record(self):
        self.controller._confirm_rematch = lambda *_: True
        self.controller._request_new_game(CLOCK, self.loaded.record.initial_position.to_position())
        self.match._end_game(MatchResult(MatchOutcome.DRAW, EndReason.REPETITION,
                                        adjudication=Adjudication.RESTART))
        self.wait(lambda: bool(self.controller.finished_matches))
        old_match = self.controller.finished_matches[0]
        self.place_all()
        self.controller.interrupt_match()
        before = self.live_snapshot()
        self.assertEqual(self.window.move_list_widget.count(), 12)
        self.assertEqual(self.window.board_widget.last_move_squares, ("1a",))
        self.assertTrue(self.window.request_current_replay())
        self.wait(lambda: self.window.replay_source() is not None)
        self.assertEqual(self.window.replay_source().record.plies, 0)
        self.assertEqual(self.window._replay.ply, 12)
        self.assertEqual(self.window.board_widget.last_move_squares, ("1a",))
        self.window.seek_replay(0)
        self.assertEqual(self.window.board_widget.last_move_squares, ())
        self.window.leave_replay()
        self.assertEqual(self.window.board_widget.last_move_squares, ("1a",))
        self.assertIs(self.controller.finished_matches[0], old_match)
        self.assertEqual(self.live_snapshot(), before)

    def test_arrows_click_and_buttons_share_navigation_and_scroll(self):
        self.open_loaded()
        panel = self.window.replay_panel
        views = panel.move_list
        panel.next_button.click()
        self.assertEqual(views.currentRow(), 1)
        self.assertEqual(self.window.board_widget.last_move_squares, ("6e", "6d"))
        QTest.keyClick(views, Qt.Key.Key_Down)
        self.assertEqual(self.window._replay.ply, 2)
        self.assertFalse(panel.last_button.isEnabled())
        self.assertFalse(panel.next_button.isEnabled())
        QTest.mouseClick(views.viewport(), Qt.MouseButton.LeftButton,
                         pos=views.visualItemRect(views.item(0)).center())
        self.assertEqual(self.window._replay.ply, 0)
        self.assertEqual(self.window.board_widget.last_move_squares, ())
        panel.last_button.click()
        panel.back_button.click()
        self.window.seek_replay(-1)
        self.assertEqual(self.window._replay.ply, 1)

    def test_viewer_suppresses_mouse_and_late_inputs_while_displaying_whose_turn(self):
        loaded = parse_ki2(artificial_document({"3e": "G"}, hand={"G": 1}, moves="▲３四金打"))
        before = self.live_snapshot()
        self.open_loaded(loaded)
        board = self.window.board_widget
        stand = self.window.black_hand_stand
        self.assertTrue(stand.active)
        slot = stand.piece_layout("G").slot
        spy_board = QSignalSpy(board.square_clicked)
        spy_piece = QSignalSpy(stand.hand_piece_clicked)
        spy_cancel = QSignalSpy(stand.hand_cancel_requested)
        QTest.mouseClick(board, Qt.MouseButton.LeftButton,
                         pos=board.get_square_rect_f("3e").center().toPoint())
        QTest.mouseClick(stand, Qt.MouseButton.LeftButton,
                         pos=stand._transform().map_rect(slot).center().toPoint())
        QTest.mouseClick(stand, Qt.MouseButton.LeftButton, pos=QPoint(0, 0))
        QTest.mouseClick(stand, Qt.MouseButton.RightButton, pos=QPoint(0, 0))
        self.assertEqual([spy.count() for spy in (spy_board, spy_piece, spy_cancel)], [0, 0, 0])
        board.square_clicked.emit("1f")
        stand.hand_piece_clicked.emit("black", "K")
        stand.hand_cancel_requested.emit("black")
        self.window.promote_button.clicked.emit()
        self.window._show_promotion_buttons("3d")
        self.assertFalse(self.window.promotion_widget.isVisible())
        self.controller.cancel_promotion_choice()
        self.window._on_undo_clicked()
        self.window._on_resign_clicked()
        self.controller.interrupt_match()
        self.assertFalse(self.controller.submit_human_move(Move(None, "1f", drop_piece="K")))
        self.assertFalse(self.match.submit_ai_move(SearchRequest(self.match.match_id, 1, "black"), Move("6e", "6d")))
        with patch.object(self.match, "check_timeout") as timeout, patch.object(self.match, "start_current_turn") as start:
            self.window._update_clock_label()
            self.assertFalse(self.controller.check_timeout())
            self.window.seek_replay(1)
            timeout.assert_not_called()
            start.assert_not_called()
        self.assertEqual(self.live_snapshot(), before)
        self.assertTrue(self.window.white_hand_stand.active)
        self.assertEqual(board.last_move_squares, ("3d",))

    def test_flip_and_resize_keep_position_and_minimum_controls_visible(self):
        session = self.open_loaded(parse_ki2(cycle_document(92)))
        self.window.seek_replay(44)
        frame = session.frame
        geometry = self.window.board_widget.geometry()
        self.window.flip_board_action.setChecked(True)
        self.window.resize(813, 340)
        self.app.processEvents()
        self.assertIs(session.frame, frame)
        self.assertEqual(session.ply, 44)
        self.assertTrue(self.window.board_widget.is_flipped())
        self.assertNotEqual(geometry, self.window.board_widget.geometry())
        panel = self.window.replay_panel
        for widget in (panel.return_button, panel.detail_button, panel.turn_label, panel.move_list):
            self.assertTrue(panel.rect().contains(widget.geometry()))
        view = panel.move_list
        self.assertEqual(view.currentRow(), 44)
        self.assertTrue(view.viewport().rect().intersects(view.visualItemRect(view.currentItem())))

    def test_readonly_information_keeps_zero_false_raw_and_source(self):
        source = parse_ki2(standard_document(
            headers="先手：<b>長い名前</b>\n大会名：<a href=example>URL</a>\n",
            metadata=metadata({
                "clock_settings": {"mode": "increment", "lose_on_time": False},
                "clock_snapshot": {"kind": "save", "committed": {"black_ms": 0},
                                   "visible_side": "white", "visible_remaining_ms": 0},
                "extras": {"future": 123},
            }),
            moves="▲６四歩\n* <img src=example>\n",
        ))
        self.open_loaded(source)
        self.window.seek_replay(1)
        self.assertIs(Ki2SavePlan(self.window.replay_source(), Path("copy.ki2")).source, source)
        contents = []

        def inspect_dialog():
            dialog = self.app.activeModalWidget()
            editor = dialog.findChild(QPlainTextEdit)
            contents.append((editor.toPlainText(), editor.isReadOnly()))
            dialog.reject()

        QTimer.singleShot(0, inspect_dialog)
        self.window.replay_panel.detail_button.click()
        text, readonly = contents[0]
        self.assertTrue(readonly)
        for phrase in ("<b>長い名前</b>", "<a href=example>URL</a>", "<img src=example>", "1手目の後",
                       "時間切れ負け：無効", "保存時の確定残高：先手 0 ms", "保存時の表示残高：後手 0 ms",
                       "終局時の確定残高：未記録", "再保存制限あり", '"future": 123'):
            self.assertIn(phrase, text)

    def test_replacement_failure_cancel_and_old_result_keep_old_ply(self):
        session = self.open_loaded()
        self.window.seek_replay(1)
        invalid = replace(self.loaded, facts=replace(self.loaded.facts, final_position_key=()))
        self.assertTrue(self.window.request_replay(invalid))
        request = self.window._replay_request
        self.wait(lambda: not self.window._replay_preparation.busy)
        self.assertIn("最終局面", self.window.replay_notice_label.text())
        self.assertIs(self.window._replay, session)
        self.assertEqual(session.ply, 1)
        self.window._on_replay_prepared(request.number, prepare_replay(self.loaded), None)
        self.assertIs(self.window._replay, session)
        self.assertTrue(self.window.request_replay(self.loaded))
        self.window.replay_notice_button.click()
        self.wait(lambda: not self.window._replay_preparation.busy)
        self.assertIs(self.window._replay, session)
        self.assertEqual(session.ply, 1)

    def test_latest_request_is_only_queued_job_and_worker_cancels_cooperatively(self):
        entered = Event()
        ran = []
        sources = [replace(self.loaded) for _ in range(3)]

        def prepare(source, *, cancelled):
            ran.append((source, current_thread()))
            if source is sources[0]:
                entered.set()
                while not cancelled():
                    time.sleep(.003)
                raise ReplayCancelled
            return prepare_replay(source, cancelled=cancelled)

        with patch("source.gui.replay_preparation.prepare_replay", side_effect=prepare):
            self.assertTrue(self.window.request_replay(sources[0]))
            self.wait(entered.is_set)
            number = self.window._replay_request.number
            self.assertTrue(self.window.request_replay(sources[1]))
            self.assertTrue(self.window.request_replay(sources[2]))
            self.window._on_replay_prepared(number, prepare_replay(sources[0]), None)
            self.assertIsNone(self.window.replay_source())
            self.wait(lambda: self.window.replay_source() is sources[2])
        self.assertEqual(len(ran), 2)
        self.assertIs(ran[0][0], sources[0])
        self.assertIs(ran[1][0], sources[2])
        self.assertIs(ran[0][1], ran[1][1])
        self.assertIsNot(ran[0][1], current_thread())

    def test_preparation_cannot_overwrite_new_game_or_match_after_undo(self):
        self.end_match()
        self.assertTrue(self.window.request_current_replay())
        request = self.window._replay_request
        ready = prepare_replay(self.controller.capture_game_record())
        self.controller.undo_move()
        self.controller.interrupt_match()
        self.window._on_replay_prepared(request.number, ready, None)
        self.assertIsNone(self.window.replay_source())
        self.assertIn("対局状態が変わった", self.window.replay_notice_label.text())
        self.assertTrue(self.window.request_replay(self.loaded))
        request = self.window._replay_request
        with patch.object(self.window.match_setting_dialog, "exec", return_value=1), patch.object(
            self.window.match_setting_dialog, "get_settings", return_value=CLOCK,
        ):
            self.window._on_match_clicked()
        self.window._on_replay_prepared(request.number, ready, None)
        self.assertIsNone(self.window.replay_source())
        self.assertEqual(self.match.position.get_phase(), "配置")

    def test_changed_and_cleared_selection_invalidates_same_match_and_same_position(self):
        self.assertTrue(self.window.request_replay(self.loaded))
        request = self.window._replay_request
        self.controller.select_hand_piece("black", "K")
        self.controller.cancel_hand_selection("black")
        self.assertTrue(self.match.is_unstarted)
        self.assertEqual(request.identity[:2], self.controller.replay_identity[:2])
        self.window._on_replay_prepared(request.number, prepare_replay(self.loaded), None)
        self.assertIsNone(self.window.replay_source())
        self.assertIn("対局状態が変わった", self.window.replay_notice_label.text())

    def test_new_game_cancel_invalid_settings_and_acceptance(self):
        session = self.open_loaded()
        self.window.seek_replay(1)
        original = self.live_snapshot()
        with patch.object(self.window.match_setting_dialog, "exec", return_value=0):
            self.window._on_match_clicked()
        self.assertIs(self.window._replay, session)
        with patch.object(self.window.match_setting_dialog, "exec", return_value=1), patch.object(
            self.window.match_setting_dialog, "get_settings", return_value={"black_player": "AI",
                                                                             "black_search_settings": 10},
        ):
            self.window._on_match_clicked()
        self.assertIs(self.window._replay, session)
        self.assertEqual((session.ply, self.live_snapshot()), (1, original))
        with patch.object(self.window.match_setting_dialog, "exec", return_value=1), patch.object(
            self.window.match_setting_dialog, "get_settings", return_value=CLOCK,
        ):
            self.window._on_match_clicked()
        self.assertIsNone(self.window.replay_source())
        self.assertEqual((self.match.position.get_phase(), len(self.match.position.move_history)), ("配置", 0))
        self.assertTrue(self.window.clock_timer.isActive())

    def test_repeated_view_release_does_not_terminate_implicit_game_on_close(self):
        before = self.live_snapshot()
        game_over = self.match.on_game_over
        with patch.object(self.match, "on_game_over", wraps=game_over) as ended:
            for _ in range(3):
                ref = weakref.ref(self.open_loaded())
                self.window.leave_replay()
                gc.collect()
                self.assertIsNone(ref())
            self.open_loaded()
            self.close_window()
            ended.assert_not_called()
        self.assertEqual(self.live_snapshot(), before)

    def test_close_during_preparation_cancels_and_reaps_without_game_over(self):
        entered = Event()
        observed_cancel = Event()

        def prepare(source, *, cancelled):
            entered.set()
            while not cancelled():
                time.sleep(.003)
            observed_cancel.set()
            raise ReplayCancelled

        with patch("source.gui.replay_preparation.prepare_replay", side_effect=prepare), patch.object(
            self.match, "on_game_over",
        ) as ended:
            self.assertTrue(self.window.request_replay(self.loaded))
            self.wait(entered.is_set)
            self.close_window()
            self.assertTrue(observed_cancel.is_set())
            ended.assert_not_called()
        self.assertTrue(self.match.is_unstarted)
        self.wait(lambda: not any(t.name.startswith("ki2-replay") and t.is_alive() for t in running_threads()))

    def test_ai_and_reaping_guard_then_view_without_new_usi_commands(self):
        worker = partial(AIWorker, arguments=("-u", str(ENGINE), "hold"),
                         timeouts=EngineTimeouts(stop_ms=100, quit_ms=100, startup_ms=2000))
        debug = self.window.debug_window
        with patch("source.controller.game_controller.AIWorker", worker):
            self.controller._request_new_game(
                {**CLOCK, "black_player": "AI", "black_engine_path": sys.executable},
                self.loaded.record.initial_position.to_position(),
            )
            self.assertFalse(self.window.request_replay(self.loaded))
            self.wait(lambda: self.match.state is GameState.WAIT_AI)
            self.assertFalse(self.window.request_replay(self.loaded))
            request = self.match._active_search
            self.controller.interrupt_match()
            self.assertTrue(self.controller._engines)
            self.assertFalse(self.window.request_replay(self.loaded))
            self.wait(lambda: self.controller.replay_unavailable() is None)
            before = self.live_snapshot()
            log = debug.log_edit.toPlainText()
            ai = self.controller.black_player
            with patch.object(ai, "start_engine", wraps=ai.start_engine) as start, patch.object(
                ai, "start_turn", wraps=ai.start_turn,
            ) as search:
                self.open_loaded()
                ai._on_move_ready(request, self.loaded.record.moves[0])
                ai._on_resigned(request)
                self.window.seek_replay(2)
                self.window.leave_replay()
                start.assert_not_called()
                search.assert_not_called()
            self.assertEqual(self.live_snapshot(), before)
            self.assertEqual(debug.log_edit.toPlainText(), log)

    def test_rematch_confirmation_and_scheduled_callback_reject_viewing(self):
        self.controller._request_new_game(CLOCK, self.loaded.record.initial_position.to_position())
        observed = []

        def confirm(status, method):
            observed.append(self.window.request_replay(self.loaded))
            return False

        self.controller._confirm_rematch = confirm
        self.match._end_game(MatchResult(MatchOutcome.DRAW, EndReason.REPETITION,
                                        adjudication=Adjudication.RESTART))
        self.assertFalse(self.window.request_replay(self.loaded))
        self.wait(lambda: self.controller.replay_unavailable() is None)
        self.assertEqual(observed, [False])
        self.open_loaded()
