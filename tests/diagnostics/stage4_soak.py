"""Run real AI-vs-AI on the Windows Qt GUI and sample its resources."""

import argparse
import builtins
from functools import wraps
import json
import os
from pathlib import Path
import sys
from threading import Lock
import time
from unittest.mock import patch

from stage4_runtime import process_memory, same_process, thread_counts

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication

from source.controller.game_controller import AIPlayer
from source.core.position import Position
from source.engine.ai_worker import AIWorker
from source.engine.match_transport import MatchTransport
from source.engine.usi_parser import move_from_usi
from source.gui.main_window import MainWindow


def run(args, stream):
    original_print = builtins.print
    began = time.monotonic()
    engine = str(args.engine.resolve(strict=True))
    pids = {}
    current_pids = {}
    starts = {}
    match_count = 0
    longest = 0.0
    total_moves = 0
    pulse_late = []
    prior_pulse = time.monotonic()
    position_repetitions = set()
    repetitions = 0
    shutdown_reason = None
    finishing = False
    match_started = began
    next_sample = began
    output_lock = Lock()

    def record(event, **fields):
        with output_lock:
            print(json.dumps(dict(event=event, at_s=round(time.monotonic() - began, 3), **fields)),
                  file=stream, flush=True)

    def quiet_board(*values, **kwargs):
        if not (values and values[0] == "board pieces ="):
            original_print(*values, **kwargs)

    app = QApplication([])
    window = MainWindow()
    controller = window.controller
    match = controller.match_controller
    settings = {"black_player": "AI", "white_player": "AI",
                "black_engine_path": engine, "white_engine_path": engine}
    end_game = match.on_game_over
    move_played = match.on_move_played
    status_changed = match.on_status_changed
    start_turn = AIPlayer.start_turn
    original_wire = MatchTransport._wire
    initialize_worker = AIWorker.__init__
    log = AIWorker._log
    seed = json.loads(args.history.read_text(encoding="utf-8"))[:args.seed_plies] if args.history else []
    fixture_args = ()
    if args.cycle:
        trial = Position()
        for move in seed + args.cycle:
            assert trial.do_move(move_from_usi(move)) and not trial.is_game_over(), move
        for _ in args.cycle:
            assert trial.undo_move()
        state = trial.get_board().copy(), trial.get_hands(), trial.get_side_to_move()
        for move in args.cycle:
            assert trial.do_move(move_from_usi(move))
        assert state == (trial.get_board(), trial.get_hands(), trial.get_side_to_move())
        fixture_args = ("-u", str(ROOT / "tests" / "fixtures" / "stage4_cycle_engine.py"),
                        str(len(seed)), *args.cycle)
    expected_positions = {}
    failures = []

    @wraps(initialize_worker)
    def set_worker_arguments(worker, *values, **kwargs):
        if fixture_args:
            kwargs["arguments"] = fixture_args
        initialize_worker(worker, *values, **kwargs)

    def capture_pid(transport, direction, line, stamp):
        if direction == ">" and line == "usi":
            pid = transport.process_id
            sample = process_memory(pid)
            if sample is not None:
                pids[pid] = (transport.side, sample["created_100ns"])
            current_pids[transport.side] = pid
        original_wire(transport, direction, line, stamp)

    @wraps(log)
    def count_commands(worker, line):
        if line in ("> usi", "> isready", "> usinewgame"):
            name = (match_count, worker.side, line)
            starts[name] = starts.get(name, 0) + 1
        if line.startswith("> position ") and line[2:] != expected_positions[worker.side]:
            record("unexpected_position", side=worker.side)
            failures.append("unexpected_position")
        if line.startswith(("> gameover ", "> stop", "> quit")):
            record("usi_shutdown", match=match_count, pid=current_pids.get(worker.side), side=worker.side, line=line)
        log(worker, line)

    @wraps(start_turn)
    def schedule_turn(player, request):
        def begin_turn():
            if match.is_current_search(request):
                expected_positions[player.side] = match.get_position_command()
                start_turn(player, request)
        QTimer.singleShot(args.turn_delay_ms, begin_turn)

    def record_status(status):
        nonlocal shutdown_reason
        shutdown_reason = status
        if "AIエラー" in status:
            failures.append(status)
        status_changed(status)

    def record_move(side, move):
        nonlocal total_moves, repetitions
        total_moves += 1
        position = match.position
        key = (position.get_side_to_move(), tuple(sorted(position.get_board().items())),
               tuple((seat, tuple(sorted(hand.items()))) for seat, hand in sorted(position.get_hands().items())))
        if key in position_repetitions:
            repetitions += 1
        position_repetitions.add(key)
        move_played(side, move)

    def start_match():
        nonlocal match_count, match_started, shutdown_reason
        match_count += 1
        match_started = time.monotonic()
        current_pids.clear()
        position_repetitions.clear()
        shutdown_reason = None
        position = Position()
        for move in seed:
            assert position.do_move(move_from_usi(move))
        controller._request_new_game(settings, position)
        record("match_start", match=match_count)

    def record_end(result):
        nonlocal longest
        duration = time.monotonic() - match_started
        longest = max(longest, duration)
        record("match_end", match=match_count, seconds=duration, result=result, status=shutdown_reason,
               plies=len(match.position.get_move_history()))
        end_game(result)

    def snapshot(event):
        all_pids = [os.getpid(), *current_pids.values()]
        counts = thread_counts(all_pids)
        engines = {side: {"pid": pid, "memory": process_memory(pid),
                          "os_threads": counts.get(pid) if counts else None}
                   for side, pid in current_pids.items()}
        record(event, match=match_count, plies=len(match.position.get_move_history()),
               total_moves=total_moves, repeated_plays=repetitions,
               gui=process_memory(os.getpid()), gui_os_threads=counts.get(os.getpid()) if counts else None,
               active_engines=sum(player.is_busy for player in controller._engines.values()),
               engine_processes=sum(data["memory"] is not None for data in engines.values()), engines=engines,
               log_lines=window.debug_window.log_edit.document().blockCount(),
               heartbeat_samples=len(pulse_late), heartbeat_max_extra_ms=max(pulse_late, default=0))
        pulse_late.clear()

    def tick():
        nonlocal prior_pulse, next_sample, finishing
        now = time.monotonic()
        pulse_late.append(max(0, round((now - prior_pulse) * 1000 - 100, 2)))
        prior_pulse = now
        if now >= next_sample:
            snapshot("sample")
            next_sample = now + args.sample_seconds
        if now - began >= args.seconds:
            if not finishing:
                finishing = True
                snapshot("before_switch")
                controller.interrupt_match()
                start_match()
                return
            if len(match.position.get_move_history()) >= len(seed) + 2:
                timer.stop()
                snapshot("before_close")
                window.close()
        elif match.is_ended() and not controller._engines:
            start_match()

    match.on_status_changed = record_status
    match.on_move_played = record_move
    if not args.debug_log:
        controller._debug_log_callback = lambda _: None
    timer = QTimer(window)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.timeout.connect(tick)
    record("configuration", engine=engine, gui_pid=os.getpid(), seconds=args.seconds,
           turn_delay_ms=args.turn_delay_ms, debug_log=args.debug_log, seed=seed, cycle=args.cycle)
    with patch.object(builtins, "print", quiet_board), patch.object(AIPlayer, "start_turn", schedule_turn), \
            patch.object(AIWorker, "__init__", set_worker_arguments), \
            patch.object(MatchTransport, "_wire", capture_pid), patch.object(AIWorker, "_log", count_commands):
        window.show()
        start_match()
        match.on_game_over = record_end
        timer.start(100)
        QTimer.singleShot((args.seconds + 60) * 1000, window.close)
        app.exec()
    survivors = {pid: side for pid, (side, creation) in pids.items() if same_process(pid, creation) is not None}
    snapshot("closed")
    record("complete", total_moves=total_moves, matches=match_count, longest_match_s=longest,
           survivor_pids=survivors, active_engines=len(controller._engines), switched=finishing,
           failures=failures,
           initialization=[(*key, count) for key, count in sorted(starts.items())])
    return int(not finishing or timer.isActive() or bool(survivors or controller._engines or failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=1800)
    parser.add_argument("--sample-seconds", type=int, default=30)
    parser.add_argument("--turn-delay-ms", type=int, default=500)
    parser.add_argument("--debug-log", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--seed-plies", type=int, default=0)
    parser.add_argument("--cycle", nargs="+")
    args = parser.parse_args()
    with args.out.open("w", encoding="utf-8") as output:
        sys.exit(run(args, output))
