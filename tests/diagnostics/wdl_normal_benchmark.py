"""Measure the same ordinary timed NNUE match in two GUI checkouts."""

import argparse
from collections import defaultdict
from contextlib import ExitStack
import gc
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
from unittest.mock import patch

from stage4_runtime import process_memory, thread_counts


def stats(values):
    values = sorted(values)
    return {"n": len(values), "median_ms": round(median(values), 4),
            "p95_ms": round(values[int(.95 * (len(values) - 1))], 4),
            "p99_ms": round(values[int(.99 * (len(values) - 1))], 4), "max_ms": round(values[-1], 4)}


def run(args, root, engine):
    sys.path.insert(0, str(args.source.resolve()))
    from PySide6.QtCore import QSettings, QTimer, Qt
    from PySide6.QtWidgets import QApplication
    from source.controller.match_clock import MatchClock
    from source.engine.ai_worker import AIWorker
    from source.engine.search_limits import SearchSettings, SearchMode
    from source.gui.evaluation_graph import EvaluationCanvas
    from source.gui.main_window import MainWindow

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    window = MainWindow(kifu_settings=QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat))
    window.resize(1120, 870)
    window.show()
    game = window.controller
    match = game.match_controller
    panel = window.search_panel
    pid = os.getpid()
    started = perf_counter()
    timer = QTimer(window, interval=20)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    monitor = QTimer(window, interval=1000)
    metric = {mode: defaultdict(list) for mode in ("hidden", "compact", "expanded")}
    samples, games = [], []
    phases = {}
    known, active = {}, set()
    engine_cpu = {}
    pending_sent, pending_reply = {}, {}
    previous_tick = {}
    current = "hidden"
    send_original, receive_original = AIWorker._send, AIWorker._on_stdout
    finish_original, move_original = MatchClock.finish_turn, match.on_move_played
    render_original = EvaluationCanvas._render
    expected = {}
    committed = 0

    def wait(predicate, timeout=90):
        deadline = perf_counter() + timeout
        while not predicate() and perf_counter() < deadline:
            app.processEvents()
            sleep(.001)
        assert predicate(), (match.state, game._status_text)

    def tick(name):
        now = perf_counter()
        if name in previous_tick:
            metric[current][name].append((now - previous_tick[name]) * 1000)
        previous_tick[name] = now

    def inspect_process(process):
        if (sample := process_memory(process)) is not None:
            created = sample["created_100ns"]
            known[process] = created
            engine_cpu[created] = sample["cpu_100ns"]
            return sample
        return None

    def sample(stage="steady"):
        engines = {p: inspect_process(p) for p in tuple(active)}
        samples.append({"s": round(perf_counter() - started, 3), "stage": stage, "graph": current,
                        "gui": process_memory(pid), "engines": engines, "threads": thread_counts((pid,))})

    def send(worker, line, **kwargs):
        process = worker._process.process_id
        if line == "usi":
            active.add(process)
            inspect_process(process)
        elif line.startswith("go "):
            assert line == "go nodes 12000"
            pending_sent[worker.side] = perf_counter()
        elif line == "quit":
            inspect_process(process)
        return send_original(worker, line, **kwargs)

    def receive(worker, line):
        if line.startswith("bestmove "):
            now = perf_counter()
            metric[current]["go_bestmove"].append((now - pending_sent.pop(worker.side)) * 1000)
            pending_reply[worker.side] = now
        return receive_original(worker, line)

    def finish_turn(clock, side):
        before = clock.snapshot_remaining()
        now = perf_counter()
        result = finish_original(clock, side)
        metric[current]["clock_settle"].append((perf_counter() - now) * 1000)
        after = clock.snapshot_remaining()
        assert after[side] == max(0, before[side] - result.elapsed_ms)
        other = "white" if side == "black" else "black"
        assert after[other] == before[other]
        expected[side] = after
        return result

    def move(side, played):
        nonlocal committed
        committed += 1
        metric[current]["bestmove_commit"].append((perf_counter() - pending_reply.pop(side)) * 1000)
        assert match.match_clock.snapshot_remaining() == expected.pop(side)
        return move_original(side, played)

    def render(canvas, painter):
        now = perf_counter()
        try:
            return render_original(canvas, painter)
        finally:
            metric[current]["draw"].append((perf_counter() - now) * 1000)

    def activate_graph():
        if panel.isVisible() and current == "hidden":
            window.search_info_action.trigger()
        if current != "hidden":
            if not panel.isVisible():
                window.search_info_action.trigger()
            panel.expand.setChecked(True)
            panel.tabs.setCurrentIndex(1)
            if current == "expanded":
                panel.enlarge.click()

    timer.timeout.connect(lambda: tick("qt_heartbeat"))
    window.clock_timer.timeout.connect(lambda: tick("clock_timer"))
    monitor.timeout.connect(sample)
    sample("startup")
    timer.start()
    monitor.start()
    settings = {
        "black_player": "AI", "white_player": "AI", "black_engine_path": str(engine), "white_engine_path": str(engine),
        "show_game_result": False, "time_mode": "main_time", "main_time_min": 3, "ai_move_min_ms": 0,
        "black_search_settings": SearchSettings(SearchMode.NODES, 12_000),
        "white_search_settings": SearchSettings(SearchMode.NODES, 12_000),
    }
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(AIWorker, "_send", send))
            stack.enter_context(patch.object(AIWorker, "_on_stdout", receive))
            stack.enter_context(patch.object(MatchClock, "finish_turn", finish_turn))
            stack.enter_context(patch.object(match, "on_move_played", move))
            stack.enter_context(patch.object(EvaluationCanvas, "_render", render))
            for current in metric:
                phases[current] = {"start_s": perf_counter() - started, "cpu_start": process_memory(pid)["cpu_100ns"]}
                previous_tick.clear()
                for _ in range(args.games_per_view):
                    committed = 0
                    game.new_game_from_settings(settings)
                    players = tuple(game._engines.values())
                    wait(lambda: match.is_ended() or committed > 0)
                    activate_graph()
                    wait(lambda: match.is_ended() and not game._engines)
                    assert committed == len(match.position.move_history) > 12
                    assert committed == len(game.evaluation_history().points)
                    assert all(not player.is_busy for player in players)
                    assert all(process_memory(p) is None for p in active)
                    assert not pending_sent and not expected
                    pending_reply.clear()  # A terminal bestmove can be a resignation without a move.
                    active.clear()
                    moves = " ".join(played.to_usi() for played in match.position.move_history)
                    games.append({"view": current, "plies": committed, "result": str(match.result),
                                  "moves_sha256": sha256(moves.encode("ascii")).hexdigest()})
                phases[current].update(end_s=perf_counter() - started, cpu_end=process_memory(pid)["cpu_100ns"])
    finally:
        monitor.stop()
        timer.stop()
        sample("pre_cleanup")
        if not match.is_ended():
            game.interrupt_match()
        window.close()
        wait(lambda: not window.isVisible() and not game._engines)
        wait(lambda: not any(t.isActive() for t in window.findChildren(QTimer)))
        gc.collect()
        sample("post_cleanup")
    assert all((pinfo := process_memory(p)) is None or pinfo["created_100ns"] != created
               for p, created in known.items())
    return {"source": args.label, "games": games, "plies": sum(g["plies"] for g in games),
            "metrics": {mode: {k: stats(v) for k, v in distributions.items()} for mode, distributions in metric.items()},
            "phases": phases, "wall_s": perf_counter() - started, "samples": samples,
            "engine_cpu_s": sum(engine_cpu.values()) / 10_000_000, "pids_reaped": len(engine_cpu)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("label")
    parser.add_argument("engine", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--games-per-view", type=int, default=6)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="roku-wdl-normal-") as temp:
        root = Path(temp)
        package = root / "engine"
        shutil.copytree(args.engine.parent, package, ignore=shutil.ignore_patterns("*.log", "*.pdb", "io_log.txt"))
        data = run(args, root, package / args.engine.name)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.label, len(data["games"]), data["plies"], round(data["wall_s"], 3), flush=True)


if __name__ == "__main__":
    main()
