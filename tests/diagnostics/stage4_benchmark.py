"""Compare archived GUI revisions using identical reproducible position requests."""

import argparse
import builtins
from contextlib import ExitStack
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from zipfile import ZipFile

from stage4_runtime import process_memory

ROOT = Path(__file__).resolve().parents[2]
REVISIONS = ("7e3b76e", "5ebe82a")


def run_child(args, stream):
    sys.path.insert(0, str(args.source))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from source.controller.game_controller import AIPlayer
    from source.controller.match_clock import MatchClock
    from source.controller.match_controller import GameState
    from source.core.position import Position
    from source.engine.ai_worker import AIWorker
    from source.engine.usi_parser import move_from_usi
    from source.engine.usi_process import USIProcess
    from source.gui.main_window import MainWindow

    def emit(event, **data):
        print(json.dumps(dict(event=event, revision=args.revision, trial=args.trial, **data)),
              file=stream, flush=True)

    histories = json.loads(args.history.read_text(encoding="utf-8"))
    plies = args.plies_before
    positions = []
    for count in plies:
        position = Position()
        for move in histories[:count]:
            assert position.do_move(move_from_usi(move)), move
        assert len(position.get_move_history()) == count and not position.is_game_over()
        positions.append(position)

    original_print = builtins.print

    def quiet_board(*values, **kwargs):
        if not (values and values[0] == "board pieces ="):
            original_print(*values, **kwargs)

    app = QApplication([])
    window = MainWindow()
    controller = window.controller
    match = controller.match_controller
    controller._debug_log_callback = lambda _: None
    started = time.perf_counter_ns
    resident = args.revision == REVISIONS[1]
    index = 0
    active = None
    match_start = None
    first_clock = None
    end_request = None
    last_committed = None
    last_join = None
    complete = False
    seen_pids = set()
    worker_times = []

    def instrument(cls, name, before=None, after=None):
        original = getattr(cls, name)

        @wraps(original)
        def invoke(obj, *values, **kwargs):
            if before:
                before(obj, values)
            result = original(obj, *values, **kwargs)
            if after:
                after(obj, values, result)
            return result

        return patch.object(cls, name, invoke)

    def start_worker(worker, _):
        worker.measurement = {"worker": len(worker_times) + 1}
        worker_times.append(worker.measurement)

    def process_launch(process, _):
        process.parent().measurement["process_start_ns"] = started()

    def process_started(worker, _):
        worker.measurement["process_started_ns"] = started()
        worker.measurement["pid"] = worker._process.process_id
        seen_pids.add(worker._process.process_id)

    def process_finished(worker, values):
        worker.measurement.update(process_finished_ns=started(), exit_code=values[0])

    def sent(worker, values, ok):
        if not ok:
            return
        now = started()
        command = values[0]
        if command.startswith("position "):
            active["position_command"] = command
        elif command.startswith("go "):
            active.update(go_ns=now, go_command=command, worker=worker.measurement["worker"],
                          pid=worker.measurement["pid"])
        elif command in ("usi", "isready", "usinewgame", "quit"):
            worker.measurement[command + "_ns"] = now

    def line_received(worker, values):
        now = started()
        line = values[0]
        if line in ("usiok", "readyok"):
            worker.measurement[line + "_ns"] = now
        elif line.startswith("bestmove "):
            if active is not None and "bestmove_ns" not in active:
                active.update(bestmove_ns=now, response=line)

    def turn_clock(_, values):
        nonlocal first_clock
        if first_clock is None:
            first_clock = started()

    def joined(_, values, result):
        nonlocal last_join
        if values and not controller.white_player.is_busy:
            last_join = started()

    move_callback = match.on_move_played
    status_callback = match.on_status_changed

    def played(side, move):
        nonlocal active, index, last_committed
        last_committed = started()
        actual_command = "position startpos moves " + " ".join(histories[:plies[index]])
        assert active.get("position_command") == actual_command, active
        assert active.get("go_command") == "go depth 1", active
        active.update(committed_ns=last_committed, move=move.to_usi())
        emit("move", **active)
        active = None
        index += 1
        move_callback(side, move)

    def status(message):
        if "AI\u30a8\u30e9\u30fc" in message:
            emit("failure", message=message)
        status_callback(message)

    def tick():
        nonlocal active, end_request, complete
        if index == len(positions):
            if end_request is None:
                end_request = started()
                if resident:
                    controller.interrupt_match()
            if not controller.white_player.is_busy:
                complete = True
                timer.stop()
                window.close()
            return
        if match.is_ended():
            timer.stop()
            window.close()
            return
        if match.state != GameState.WAIT_HUMAN or (not resident and controller.white_player.is_busy):
            return
        match.position = positions[index]
        match.state = GameState.READY
        active = {"index": index + 1, "ply_before": plies[index],
                  "phase": match.position.get_phase(), "turn_ns": started()}
        match.start_current_turn()

    settings = {"black_player": "Human", "white_player": "AI",
                "white_engine_path": str(args.engine), "time_mode": "none"}
    match.on_move_played = played
    match.on_status_changed = status
    timer = QTimer(window)
    timer.timeout.connect(tick)
    with ExitStack() as stack:
        for hook in (
            patch.object(builtins, "print", quiet_board),
            instrument(AIWorker, "start", before=start_worker),
            instrument(USIProcess, "start", before=process_launch),
            instrument(AIWorker, "_on_started", before=process_started),
            instrument(AIWorker, "_on_process_finished", before=process_finished),
            instrument(AIWorker, "_send", after=sent),
            instrument(AIWorker, "_on_stdout", before=line_received),
            instrument(MatchClock, "start_turn", before=turn_clock),
            instrument(AIPlayer, "_finish_thread", after=joined),
        ):
            stack.enter_context(hook)
        window.show()
        match_start = started()
        controller.new_game_from_settings(settings)
        timer.start(5)
        QTimer.singleShot(30000, window.close)
        app.exec()
    for worker in worker_times:
        emit("worker", **worker)
    emit("match", start_ns=match_start, first_clock_ns=first_clock, end_request_ns=end_request,
         last_move_ns=last_committed, all_joined_ns=last_join, completed=complete, moves=index,
         survivors=[pid for pid in seen_pids if process_memory(pid) is not None])
    return int(not complete)


def stats(values):
    values = sorted(values)
    samples = values if len(values) > 1 else values * 2
    quartiles = statistics.quantiles(samples, n=4, method="inclusive")
    percentile = statistics.quantiles(samples, n=100, method="inclusive")[94]
    return dict(n=len(values), mean=statistics.mean(values), median=statistics.median(values),
                q1=quartiles[0], q3=quartiles[2], p95=percentile,
                min=values[0], max=values[-1])


def summarize(rows):
    def interval(row, end, start):
        return (row[end] - row[start]) / 1e6

    summary = {}
    for revision in REVISIONS:
        moves, workers, matches = ([row for row in rows if row["event"] == event
                                   and row["revision"] == revision]
                                  for event in ("move", "worker", "match"))
        if not all(row["completed"] and not row["survivors"] for row in matches):
            raise RuntimeError(f"Incomplete match: {revision}")
        startup = [interval(row, "process_started_ns", "process_start_ns") for row in workers]
        initialization = [interval(row, "usinewgame_ns", "usi_ns") for row in workers]
        summary[revision] = {
            "process_start_ms": stats(startup),
            "usi_initialization_ms": stats(initialization),
            "isready_ms": stats([interval(row, "readyok_ns", "isready_ns") for row in workers]),
            "match_sum_start_and_usi_ms": stats([
                sum(start + init for row, start, init in zip(workers, startup, initialization)
                    if row["trial"] == match["trial"]) for match in matches
            ]),
            "explore_first_ms": stats([interval(row, "bestmove_ns", "go_ns") for row in moves if row["index"] == 1]),
            "explore_later_ms": stats([interval(row, "bestmove_ns", "go_ns") for row in moves if row["index"] > 1]),
            "explore_all_ms": stats([interval(row, "bestmove_ns", "go_ns") for row in moves]),
            "turn_response_ms": stats([interval(row, "committed_ns", "turn_ns") for row in moves]),
            "match_request_to_clock_ms": stats([interval(row, "first_clock_ns", "start_ns") for row in matches]),
            "last_move_to_join_ms": stats([interval(row, "all_joined_ns", "last_move_ns") for row in matches]),
        }
        if all("process_finished_ns" in row for row in workers):
            summary[revision]["quit_to_process_exit_ms"] = stats([
                interval(row, "process_finished_ns", "quit_ns") for row in workers
            ])
        if revision == REVISIONS[1]:
            summary[revision]["match_end_to_join_ms"] = stats([
                interval(row, "all_joined_ns", "end_request_ns") for row in matches
            ])
    return summary


def archive_versions(destination):
    for revision in REVISIONS:
        archive = destination / f"{revision}.zip"
        subprocess.run(["git", "archive", "--format=zip", f"--output={archive}", revision],
                       cwd=ROOT, check=True)
        with ZipFile(archive) as bundle:
            bundle.extractall(destination / revision)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(args):
    args.out.mkdir(parents=True, exist_ok=True)
    metadata = dict(python=sys.version, platform=platform.platform(), processor=platform.processor(),
                    engine=str(args.engine), engine_sha256=sha256(args.engine), history_sha256=sha256(args.history),
                    trials_per_revision=args.trials, plies_before=args.plies_before,
                    order="AB, BA alternating", search="go depth 1",
                    qt_platform="offscreen", setup="one white AI, paired fixed positions, debug callback disabled")
    eval_path = args.engine.parent / "eval" / "nn.bin"
    if eval_path.is_file():
        metadata["eval_sha256"] = sha256(eval_path)
    from PySide6 import __version__
    metadata["pyside"] = __version__
    (args.out / "benchmark-conditions.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    raw = args.out / "benchmark-raw.jsonl"
    with tempfile.TemporaryDirectory(prefix="66gui-stage4-") as directory, raw.open("w", encoding="utf-8") as stream:
        destination = Path(directory)
        archive_versions(destination)
        for trial in range(1, args.trials + 1):
            for revision in (REVISIONS if trial % 2 else REVISIONS[::-1]):
                completed = subprocess.run([
                    sys.executable, "-X", "faulthandler", __file__, "--engine", str(args.engine),
                    "--out", str(args.out), "--history", str(args.history), "--trial", str(trial),
                    "--source", str(destination / revision), "--revision", revision,
                    "--plies-before", *map(str, args.plies_before),
                ], cwd=destination / revision, capture_output=True, encoding="utf-8", timeout=45)
                for line in completed.stdout.splitlines():
                    if line.startswith("{"):
                        print(line, file=stream, flush=True)
                if completed.returncode:
                    print(completed.stderr, file=sys.stderr)
                    completed.check_returncode()
    rows = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    summary = summarize(rows)
    previous, current = (summary[revision] for revision in REVISIONS)
    summary["median_reduction_percent"] = {
        key: 100 * (1 - current[key]["median"] / previous[key]["median"])
        for key in ("turn_response_ms", "match_sum_start_and_usi_ms")
    }
    (args.out / "benchmark-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--plies-before", nargs="+", type=int,
                        default=[1, 3, 5, 7, 9, 11, 13, 15, 17, 19])
    parser.add_argument("--trial", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--revision", help=argparse.SUPPRESS)
    args = parser.parse_args()
    for name in ("engine", "history", "out"):
        setattr(args, name, getattr(args, name).resolve())
    sys.exit(run_child(args, sys.stdout) if args.source else run(args))
