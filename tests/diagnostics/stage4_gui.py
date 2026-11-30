"""Replay GUI inputs, compare clock settings, and sample engine process memory."""

import argparse
import builtins
from functools import wraps
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from stage4_benchmark import REVISIONS, archive_versions
from stage4_runtime import process_memory, same_process


def run_child(args):
    sys.path.insert(0, str(args.source))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from source.controller.game_controller import AIPlayer
    from source.controller.match_clock import MatchClock
    from source.controller.match_controller import GameState
    from source.core.move import Move
    from source.engine.ai_worker import AIWorker
    from source.engine.usi_parser import move_from_usi
    from source.gui.main_window import MainWindow

    moves = json.loads(args.history.read_text(encoding="utf-8"))
    original_print = builtins.print

    def quiet_board(*values, **kwargs):
        if not (values and values[0] == "board pieces ="):
            original_print(*values, **kwargs)

    def emit(event, **data):
        print(json.dumps(dict(event=event, revision=args.revision, scenario=args.scenario, **data)), flush=True)

    app = QApplication([])
    window = MainWindow()
    controller = window.controller
    match = controller.match_controller
    controller._debug_log_callback = lambda _: None
    dialog = window.match_setting_dialog
    if args.scenario == "clock":
        return check_clock(dialog, MatchClock, emit)
    if args.scenario.startswith("timed-"):
        return check_timed_gui(args, app, window, GameState, AIWorker, QTimer, emit, quiet_board)

    sides = {"hh": (), "ha": ("white",), "ah": ("black",), "aa": ("black", "white")}[args.scenario]
    settings_radio = dialog.no_time_radio
    settings_radio.setChecked(True)
    for side in ("black", "white"):
        getattr(dialog, f"{side}_{'engine' if side in sides else 'human'}_radio").setChecked(True)
        engine = args.white_engine if side == "white" and args.white_engine else args.engine
        getattr(dialog, f"{side}_engine_combo").setEditText(str(engine))

    pids = {}
    expected = {}
    commands = []
    failures = []
    result = []
    memory = []
    per_side_start = {}
    worker_threads = {}
    ready_seats = set()
    first_clock_ready_seats = None
    terminal = None
    moves_done = 0
    placed = 0
    promoted = 0
    drops = 0
    captures = 0
    promoted_choice = False
    tried_no_promote = False
    undo_checked = False
    invalid_checked = False
    started = AIWorker._on_started
    start_turn = AIPlayer.start_turn
    log = AIWorker._log
    status_callback = match.on_status_changed
    end_callback = match.on_game_over
    move_callback = match.on_move_played
    start_clock = MatchClock.start_turn
    cool_until = 0

    @wraps(started)
    def capture_pid(worker):
        pid = worker._process.process_id
        sample = process_memory(pid)
        if sample is not None:
            pids[pid] = sample["created_100ns"]
        per_side_start.setdefault(worker.side, []).append(pid)
        started(worker)

    @wraps(start_turn)
    def expect_position(player, request):
        history = " ".join(move.to_usi() for move in match.position.get_move_history())
        expected[player.side] = "position startpos" + (f" moves {history}" if history else "")
        start_turn(player, request)
        worker_threads.setdefault(player.side, set()).add(id(player._thread))

    def snapshot(kind, side=None):
        values = [sample for pid, creation in tuple(pids.items())
                  if (sample := same_process(pid, creation)) is not None]
        gui = process_memory(os.getpid())
        memory.append({"kind": kind, "side": side, "processes": len(values), "gui": gui,
                       "engines": {key: sum(record[key] for record in values)
                                   for key in ("rss_bytes", "private_bytes")}})

    @wraps(log)
    def trace_worker(worker, line):
        if line == "> usinewgame":
            ready_seats.add(worker.side)
        if line.startswith(("> position ", "> go ", "< bestmove ", "> gameover ", "> quit", "> stop",
                            "> usi", "> isready")):
            commands.append({"side": worker.side, "line": line})
        if line.startswith("> position ") and line[2:] != expected[worker.side]:
            failures.append({"position": line, "expected": expected[worker.side]})
        if line.startswith("< bestmove "):
            snapshot("bestmove", worker.side)
        log(worker, line)

    @wraps(start_clock)
    def capture_first_clock(clock, side):
        nonlocal first_clock_ready_seats
        if first_clock_ready_seats is None:
            first_clock_ready_seats = sorted(ready_seats)
            if args.revision == REVISIONS[1] and ready_seats != set(sides):
                failures.append("Clock started before both configured engines were ready")
        start_clock(clock, side)

    def status(message):
        if "AI\u30a8\u30e9\u30fc" in message:
            failures.append(message)
        status_callback(message)

    def record_result(outcome):
        nonlocal terminal
        result.append(outcome)
        if outcome in ("black", "white") and match.position.is_game_over():
            position = match.position
            side = match.current_side()
            drops = [
                Move(None, destination, drop_piece=piece)
                for piece, count in position.get_hands()[side].items() if count > 0
                for destination, value in position.get_board().items() if value is None
            ]
            terminal = {"winner": outcome, "checked": position.is_in_check(side),
                        "drop_escapes": [move.to_usi() for move in drops if position.is_legal_move(move)],
                        "last_move": position.get_move_history()[-1].to_usi()}
        if end_callback:
            end_callback(outcome)

    def played(side, move):
        nonlocal moves_done
        moves_done += 1
        move_callback(side, move)

    match.on_status_changed = status
    match.on_game_over = record_result
    match.on_move_played = played

    def click_move(move):
        side = match.current_side()
        if move.is_drop:
            stand = window.black_hand_stand if side == "black" else window.white_hand_stand
            stand.hand_piece_clicked.emit(side, move.drop_piece)
        else:
            window.board_widget.square_clicked.emit(move.from_square)
        window.board_widget.square_clicked.emit(move.to_square)
        choice = controller.match_controller.current_player()
        if choice.is_human and choice._pending_promotion_moves:
            assert window.promotion_widget.isVisible()
            (window.promote_button if move.promote else window.no_promote_button).click()
            return True
        return False

    def current_move(ply):
        position = match.position
        if args.scenario == "hh":
            return move_from_usi(moves[ply])
        side = match.current_side()
        if position.get_phase() == "\u914d\u7f6e":
            rank = "f" if side == "black" else "a"
            own_plies = ply // 2
            return Move(None, "654321"[own_plies] + rank, drop_piece="KGSNLR"[own_plies])
        options = sorted(position.get_all_legal_moves(), key=lambda item: item.to_usi())
        takes = [item for item in options if position.get_piece_at(item.to_square)]
        return random.Random(ply).choice(takes or options)

    plies = args.plies

    def close_when_done(ply):
        return match.is_ended() or ply >= plies or bool(failures)

    def advance():
        nonlocal placed, promoted, drops, captures, promoted_choice, tried_no_promote
        nonlocal undo_checked, invalid_checked, cool_until
        try:
            position = match.position
            ply = len(position.get_move_history())
            if close_when_done(ply):
                timer.stop()
                snapshot("before_close")
                window.close()
                return
            if match.state != GameState.WAIT_HUMAN or time.monotonic() < cool_until:
                return
            if sides and args.revision == REVISIONS[0] and any(
                    isinstance(player, AIPlayer) and player.is_busy
                    for player in (controller.black_player, controller.white_player)):
                return
            snapshot("human_turn")
            if not invalid_checked:
                side = match.current_side()
                stand = window.black_hand_stand if side == "black" else window.white_hand_stand
                king = position.get_hand_count(side, "K")
                if king:
                    stand.hand_piece_clicked.emit(side, "K")
                    window.board_widget.square_clicked.emit("6e")
                    assert len(position.get_move_history()) == ply
                    assert position.get_hand_count(side, "K") == king
                    controller.clear_human_selection()
                    invalid_checked = True
            if not undo_checked and ply >= 14:
                undo_count = 1 if not sides else 2
                controller.undo_move()
                assert position.get_move_history() and len(position.get_move_history()) == ply - undo_count
                assert window.move_list_widget.count() == ply - undo_count
                undo_checked = True
                return
            move = current_move(ply)
            side = match.current_side()
            hand_count = position.get_hand_count(side, move.drop_piece) if move.is_drop else None
            took = position.get_piece_at(move.to_square)
            was_placement = position.get_phase() == "\u914d\u7f6e"
            if not sides and move.promote and not tried_no_promote:
                plain = Move(move.from_square, move.to_square)
                if position.is_legal_move(plain):
                    assert click_move(plain)
                    assert position.get_move_history()[-1] == plain
                    controller.undo_move()
                    assert len(position.get_move_history()) == ply
                    tried_no_promote = True
            choice_shown = click_move(move)
            assert position.get_move_history()[-1] == move
            assert window.move_list_widget.count() == ply + 1
            if move.promote:
                promoted += 1
                promoted_choice |= choice_shown
            if took:
                captures += 1
            if move.is_drop:
                assert position.get_hand_count(side, move.drop_piece) == hand_count - 1
                if was_placement:
                    placed += 1
                else:
                    drops += 1
            cool_until = time.monotonic() + 0.01
        except Exception:
            import traceback
            failures.append(traceback.format_exc())

    timer = QTimer(window)
    timer.timeout.connect(advance)
    with patch.object(builtins, "print", quiet_board), patch.object(AIWorker, "_on_started", capture_pid), \
            patch.object(AIWorker, "_log", trace_worker), patch.object(AIPlayer, "start_turn", expect_position), \
            patch.object(MatchClock, "start_turn", capture_first_clock):
        window.show()
        if args.revision == REVISIONS[1]:
            window.debug_window.show()
        with patch.object(dialog, "exec", return_value=True):
            window._on_match_clicked()
        timer.start(5)
        QTimer.singleShot(40000, window.close)
        app.exec()

    snapshot("closed")
    survivors = [pid for pid, creation in pids.items() if same_process(pid, creation) is not None]
    for row in memory:
        emit("memory", **row)
    for row in commands:
        emit("usi", **row)
    ply = len(match.position.get_move_history())
    emit("complete", plies=ply, moves_done=moves_done, placed=placed, promoted=promoted, drops=drops,
         captures=captures, no_promote=tried_no_promote, promote_choice=promoted_choice,
         live_undo=undo_checked, invalid_rejection=invalid_checked, pids=per_side_start,
         survivors=survivors, results=result, timer_still_active=timer.isActive(), failures=failures,
         qt_ai_threads={side: len(identities) for side, identities in worker_threads.items()},
         first_clock_ready_seats=first_clock_ready_seats, terminal=terminal,
         debug_visible_after_close=window.debug_window.isVisible())
    return int(bool(failures or survivors or timer.isActive() or window.debug_window.isVisible()))


def check_clock(dialog, MatchClock, emit):
    radios = {"main_time": dialog.time_main_radio, "byoyomi": dialog.byoyomi_radio,
              "increment": dialog.increment_radio, "none": dialog.no_time_radio}
    for mode, radio in radios.items():
        for common in (True, False):
            for zero_byoyomi in (False, True):
                radio.setChecked(True)
                for widget in (dialog.time_common_check, dialog.byoyomi_common_check,
                               dialog.increment_common_check):
                    widget.setChecked(common)
                dialog.lose_on_time_check.setChecked(True)
                for prefix, time_min, byoyomi, increment in (
                        ("", 2, 5, 1), ("black_", 2, 5, 1), ("white_", 3, 7, 3)):
                    getattr(dialog, prefix + "main_min_spin").setValue(time_min)
                    getattr(dialog, prefix + "byoyomi_sec_spin").setValue(0 if zero_byoyomi else byoyomi)
                    getattr(dialog, prefix + "increment_sec_spin").setValue(increment)
                settings = dialog.get_settings()
                clock = MatchClock(settings)
                report = {}
                for side in ("black", "white"):
                    clock.start_turn(side)
                    clock.elapsed_ms = lambda: 300
                    try:
                        before = clock.visible_remaining_ms(side)
                        limit = None if mode == "none" else (
                            clock.byoyomi_ms[side] if mode == "byoyomi" else clock.remaining_ms[side]
                        )
                        edge = None
                        if limit is not None:
                            clock.elapsed_ms = lambda: limit
                            at_limit = clock.is_current_turn_timeout()
                            clock.elapsed_ms = lambda: limit + 1
                            over_limit = clock.is_current_turn_timeout()
                            clock.lose_on_time = False
                            disabled = clock.is_current_turn_timeout()
                            clock.lose_on_time = True
                            edge = [at_limit, over_limit, disabled]
                        clock.elapsed_ms = lambda: 300
                        report[side] = {"before": before, "timeout": clock.is_current_turn_timeout(),
                                        "finish": vars(clock.finish_turn(side)),
                                        "after": clock.visible_remaining_ms(side),
                                        "at_limit_over_limit_flag_disabled": edge}
                    except AttributeError as exc:
                        report[side] = {"failure": str(exc)}
                    clock.stop_current_turn()
                emit("clock", mode=mode, common=common, zero_byoyomi=zero_byoyomi,
                     config={key: settings[key] for key in settings if key.startswith(("black_", "white_"))
                             and key.endswith(("_ms", "_min"))},
                     results=report)
    return 0


def check_timed_gui(args, app, window, GameState, AIWorker, QTimer, emit, quiet_board):
    controller = window.controller
    controller._debug_log_callback = lambda _: None
    match = controller.match_controller
    dialog = window.match_setting_dialog
    mode = args.scenario.removeprefix("timed-")
    radio = {"main": dialog.time_main_radio, "byoyomi": dialog.byoyomi_radio,
             "increment": dialog.increment_radio}[mode]
    radio.setChecked(True)
    dialog.lose_on_time_check.setChecked(True)
    dialog.byoyomi_sec_spin.setValue(0 if mode == "main" else 5)
    dialog.main_min_spin.setValue(2)
    dialog.black_human_radio.setChecked(True)
    dialog.white_engine_radio.setChecked(True)
    dialog.white_engine_combo.setEditText(str(args.engine))
    phase = "first"
    result = []
    failures = []
    pids = {}
    old_player = controller.white_player
    started = AIWorker._on_started
    saved = {}
    original_game_over = match.on_game_over

    @wraps(started)
    def started_pid(worker):
        pid = worker._process.process_id
        sample = process_memory(pid)
        if sample is not None:
            pids[pid] = sample["created_100ns"]
        started(worker)

    def record_result(value):
        result.append(value)
        if original_game_over is not None:
            original_game_over(value)

    def advance():
        nonlocal phase, old_player
        try:
            clock = controller.match_clock
            if phase == "first" and match.state == GameState.WAIT_HUMAN:
                old_player = controller.white_player
                saved.update(initial=clock.remaining_ms.copy(), old_match_id=match._match_id)
                clock.turn_started_at -= 0.25
                window.black_hand_stand.hand_piece_clicked.emit("black", "K")
                window.board_widget.square_clicked.emit("6f")
                assert len(match.position.get_move_history()) == 1
                phase = "second_human_turn"
            elif phase == "second_human_turn" and match.state == GameState.WAIT_HUMAN:
                assert len(match.position.get_move_history()) == 2
                saved["before_timeout"] = clock.remaining_ms.copy()
                clock.turn_started_at -= 125
                phase = "timeout"
            elif phase == "timeout" and match.is_ended():
                assert result[-1] == "white" and clock.turn_started_at is None
                saved["after_timeout"] = clock.remaining_ms.copy()
                assert len(match.position.get_move_history()) == window.move_list_widget.count() == 2
                window.undo_button.click()
                phase = "resume"
            elif phase == "resume" and match.state == GameState.WAIT_HUMAN:
                assert not match.position.get_move_history() and window.move_list_widget.count() == 0
                assert clock.current_side == "black" and clock.turn_started_at is not None
                saved.update(after_undo=clock.remaining_ms.copy(), new_match_id=match._match_id)
                if args.revision == REVISIONS[1]:
                    assert saved["old_match_id"] != match._match_id and old_player is not controller.white_player
                    assert not old_player.is_busy and clock.remaining_ms == saved["initial"] and len(pids) == 2
                timer.stop()
                phase = "complete"
                window.close()
        except Exception:
            import traceback
            failures.append(traceback.format_exc())
            timer.stop()
            window.close()

    timer = QTimer(window)
    timer.timeout.connect(advance)
    match.on_game_over = record_result
    with patch.object(builtins, "print", quiet_board), patch.object(AIWorker, "_on_started", started_pid):
        window.show()
        with patch.object(dialog, "exec", return_value=True):
            window._on_match_clicked()
        timer.start(5)
        QTimer.singleShot(15000, window.close)
        app.exec()
    survivors = [pid for pid, creation in pids.items() if same_process(pid, creation) is not None]
    emit("timed_complete", phase=phase, result=result, pids=list(pids), survivors=survivors,
         failures=failures, **saved)
    return int(phase != "complete" or bool(survivors))


def run(args):
    failed = False
    with tempfile.TemporaryDirectory(prefix="66gui-stage4-gui-") as directory, \
            args.out.open("w", encoding="utf-8") as output:
        destination = Path(directory)
        archive_versions(destination)
        for revision in REVISIONS:
            for scenario in args.scenarios:
                command = [
                    sys.executable, "-X", "faulthandler", __file__, "--engine", str(args.engine), "--out",
                    str(args.out), "--history", str(args.history), "--source", str(destination / revision),
                    "--revision", revision, "--scenario", scenario, "--plies", str(args.plies),
                ]
                if args.white_engine:
                    command.extend(("--white-engine", str(args.white_engine)))
                completed = subprocess.run(command, cwd=destination / revision, capture_output=True,
                                           encoding="utf-8", errors="replace", timeout=55)
                for line in completed.stdout.splitlines():
                    if line.startswith("{"):
                        print(line, file=output)
                if completed.stderr:
                    print(json.dumps({"event": "child_stderr", "revision": revision, "scenario": scenario,
                                      "text": completed.stderr}), file=output)
                print(json.dumps({"event": "child_exit", "revision": revision, "scenario": scenario,
                                  "returncode": completed.returncode}), file=output, flush=True)
                failed |= completed.returncode != 0
    return int(failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--white-engine", type=Path)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--plies", type=int, default=48)
    parser.add_argument("--scenarios", nargs="+", default=["clock", "hh", "ha", "ah", "aa"])
    parser.add_argument("--source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--revision", help=argparse.SUPPRESS)
    parser.add_argument("--scenario", help=argparse.SUPPRESS)
    args = parser.parse_args()
    for name in ("engine", "history", "out"):
        setattr(args, name, getattr(args, name).resolve())
    if args.white_engine:
        args.white_engine = args.white_engine.resolve()
    sys.exit(run_child(args) if args.source else run(args))
