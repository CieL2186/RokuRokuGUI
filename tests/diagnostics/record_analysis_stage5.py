"""Run record-analysis verification on Windows using product entry points."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import contextmanager
import gc
import json
import os
from pathlib import Path
from random import Random
import sys
from threading import enumerate as threads
from time import monotonic
from unittest.mock import patch

from analysis_soak import ProtocolTrace, distribution, hash_file, observed_workers, precise_timer, set_affinity, wait
from stage4_runtime import process_memory, same_process, thread_counts

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from qt_test_support import destroy_widgets, run_events_for
from source.controller.analysis_controller import AnalysisEngine
from source.controller.record_analysis_controller import RecordAnalysisState
from source.core.position import Position
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.usi_parser import BestMoveKind, move_from_usi
from source.gui.main_window import MainWindow
from source.kifu.analysis_session import AnalysisSession, replay_search_position
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from source.kifu.record_analysis_file import load_record_analysis
from source.kifu.replay import ReplaySession
from test_analysis_session import HISTORY, history_replay


def emit(event, **data):
    print(json.dumps({"event": event, **data}, ensure_ascii=False), flush=True)


class TimerResidualError(AssertionError):
    pass


def synthetic_replay(plies):
    """Build a legal, deterministic long KI2 v2 without repeated battle positions."""
    moves = list(HISTORY[:14])
    position = Position()
    for token in moves:
        assert position.do_move(move_from_usi(token)), token
    visited = {position.repetition_key()}
    random = Random(741758)
    while len(moves) < plies:
        candidates = [move for move in position.iter_legal_moves() if not move.is_drop and not move.promote
                      and position.board[move.to_square] is None]
        candidates.sort(key=lambda move: move.to_usi())
        random.shuffle(candidates)
        for move in candidates:
            assert position.do_move(move), move
            key = position.repetition_key()
            if key not in visited and not position.is_in_check(position.side_to_move):
                visited.add(key)
                moves.append(move.to_usi())
                break
            assert position.undo_move()
        else:
            raise AssertionError(("quiet history blocked", len(moves)))
    return history_replay(history=moves, games_plies=len(moves)).prepared


def open_file(window, path):
    window._update_match_actions()
    before = window._replay
    with patch.object(window.file_actions.dialogs, "choose_open", return_value=path):
        assert window.open_kifu_action.isEnabled()
        window.open_kifu_action.trigger()
    wait(lambda: window._replay is not None and window._replay is not before, "open KI2/RRKIFU")
    assert window.show_record_analysis()
    return window._replay.prepared


@contextmanager
def window_scope(path):
    window = MainWindow(kifu_settings=QSettings(str(path), QSettings.Format.IniFormat))
    window.resize(1150, 790)
    window.show()
    timings = timings_for(window)
    try:
        with patch.object(window.file_actions.dialogs, "confirm", return_value=True):
            yield window
    finally:
        with patch.object(window.file_actions.dialogs, "confirm", return_value=True):
            window.close()
            wait(lambda: not window.isVisible() and not window.record_analysis_controller.busy
                 and not window.analysis_controller.busy and not window._record_io.busy
                 and not window._replay_preparation.busy, "close window", 15)
        active = [name for name, timer in timings.items() if timer.isActive()]
        destroy_widgets(window, window.debug_window)
        if active:
            raise TimerResidualError(active)


def timings_for(window):
    batch = window.record_analysis_controller
    search = batch._search
    return {"search": window._search_timer, "clock": window.clock_timer, "close_retry": window._close_retry,
            "match_action_refresh": window._match_action_refresh, "replay_preparation": window._replay_preparation._timer,
            "batch_debounce": search._debounce}


def files(window, path, save):
    panel = window.record_analysis_panel
    button = panel.save_button if save else panel.load_button
    assert button.isEnabled(), (window.record_analysis_controller.state, panel.archive_status.text())
    started = monotonic()
    memory_before = process_memory(os.getpid())
    with patch.object(window, "_choose_record_file", return_value=path), \
            patch.object(window, "_record_file_error") as error:
        button.click()
        wait(lambda: not window._record_io.busy and window._record_load is None, "archive I/O", 40)
        assert not error.call_args_list, error.call_args_list
    emit("archive_io", save=save, bytes=path.stat().st_size, seconds=monotonic() - started,
         memory_before=memory_before, memory_after=process_memory(os.getpid()))


def check_rows(analysis):
    rows = analysis.saved_results()
    status = Counter()
    ranks = Counter()
    for ply, result in rows:
        position = replay_search_position(ReplaySession(analysis.prepared, ply)).to_position()
        status[result.status.value] += 1
        if result.reply and result.reply.kind is BestMoveKind.MOVE:
            assert position.is_legal_move(result.reply.move), (ply, result.reply)
        if result.candidates:
            ranks[len(result.candidates)] += 1
        for candidate in result.candidates:
            if candidate.pv:
                first = candidate.pv.split()[0]
                if first not in ("resign", "win"):
                    assert position.is_legal_move(move_from_usi(first)), (ply, candidate)
    return {"rows": len(rows), "status": dict(status), "candidate_count_distribution": dict(ranks)}


class ArchiveTrace(ProtocolTrace):
    def __init__(self):
        self.commands = []
        super().__init__(emit)

    def sent(self, worker, command):
        if command.startswith(("position ", "go ")):
            self.commands.append(command)
        super().sent(worker, command)

    def check_closed(self):
        self.check()
        assert not self.active, self.active
        assert not [pid for pid, started in self.processes.items() if same_process(pid, started)], self.processes
        wait(lambda: not [t for t in threads() if t.name.startswith("record-analysis")], "Python analysis workers")


def verify_commands(trace, replay, first, last, settings):
    session = AnalysisSession(ReplaySession(replay))
    expected = []
    for ply in range(first, last + 1):
        session.select_record_ply(ply)
        available = session.availability()
        if available.target is not None:
            expected.extend((available.target.position_command, settings.limits()[0]))
    assert trace.commands == expected, (len(trace.commands), len(expected), first, last)


class Monitor:
    def __init__(self, window, trace):
        self.window, self.trace = window, trace
        self.started = self.previous = monotonic()
        self.timing = Counter()
        self.latest = {}
        self.heartbeat = precise_timer(25, self.tick)
        self.sampling = precise_timer(5000, self.sample)
        self.heartbeat.start()
        self.sampling.start()
        self.sample()

    def tick(self):
        now = monotonic()
        self.timing[round((now - self.previous) * 10_000)] += 1
        self.previous = now

    def sample(self):
        now = monotonic()
        batch = self.window.record_analysis_controller
        pids = {"gui": os.getpid(), "engine": batch._search.pid}
        native = thread_counts([pid for pid in pids.values() if pid is not None]) or {}
        values = {}
        for key, pid in pids.items():
            raw = process_memory(pid) if pid else None
            if raw is None:
                continue
            previous = self.latest.get((key, pid))
            self.latest[key, pid] = now, raw["cpu_100ns"]
            row = dict(raw, pid=pid, threads=native.get(pid))
            if previous:
                row["cpu_percent_of_one_logical_processor"] = (raw["cpu_100ns"] - previous[1]) / (now - previous[0]) / 1e5
            values[key] = row
        emit("sample", seconds=now - self.started, current_ply=batch.current_ply,
             completed=batch.analysis.processed_count if batch.analysis else 0, values=values)

    def stop(self):
        self.heartbeat.stop()
        self.sampling.stop()
        self.sample()
        emit("heartbeat", interval=25, distribution=distribution(self.timing))


def soak(args, resume=False):
    kifu = args.out / "soak.ki2"
    archive = args.out / "soak.checkpoint.analysis.json"
    if not resume:
        assert not kifu.exists() and not archive.exists(), args.out
        replay = synthetic_replay(args.plies)
        save_ki2(Ki2SavePlan(replay.source, kifu, Ki2OutputFormat.ENRICHED))
    original = hash_file(kifu)
    settings = AnalysisSearchSettings(AnalysisSearchMode.MOVETIME, args.movetime, 3)
    engine = AnalysisEngine(str(args.engine.resolve()))
    trace = ArchiveTrace()
    emit("soak_setup", mode="resume" if resume else "start", seconds=args.seconds, movetime=args.movetime,
         engine_sha256=hash_file(args.engine), eval_sha256=hash_file(args.engine.parent / "eval" / "nn.bin") if (args.engine.parent / "eval" / "nn.bin").is_file() else None,
         kifu_sha256=original, gui_pid=os.getpid())
    with observed_workers(trace), window_scope(args.out / "soak-settings.ini") as window:
        replay = open_file(window, kifu)
        batch = window.record_analysis_controller
        panel = window.record_analysis_panel
        first = 0
        if resume:
            files(window, archive, False)
            previously_saved = batch.analysis.saved_results()
            first = batch.current_ply
            assert first == len(previously_saved) and first < replay.total_plies
            assert batch.analysis.settings == settings
            with patch.object(window, "_choose_record_resume_engine", return_value=engine):
                panel.resume_button.click()
        else:
            assert batch.open(replay, engine, settings=settings)
        wait(lambda: trace.counts["go"] > 0, ("first search", batch.error), 60)
        started = trace.last_go
        monitor = Monitor(window, trace)
        changes = 0
        try:
            deadline = started + (max(args.seconds, 1800) if not args.pilot else args.seconds)
            if resume:
                deadline = started + 1500
            while monotonic() < deadline and batch.state is RecordAnalysisState.RUNNING:
                ply = (0, 11, 12, 13, replay.total_plies)[changes % 5]
                window.seek_replay(ply)
                assert window._replay.ply == panel.graph.selected == ply
                assert window.board_widget._board == replay.frames[ply].board_for_display()
                changes += 1
                run_events_for(700)
            active_seconds = monotonic() - started
        finally:
            monitor.stop()
        if resume:
            wait(lambda: batch.state is RecordAnalysisState.COMPLETE and not batch.busy, batch.error, 20)
            assert batch.analysis.saved_results()[:first] == previously_saved
            assert batch.analysis.processed_count == replay.total_plies + 1
            verify_commands(trace, replay, first, replay.total_plies, settings)
            files(window, args.out / "soak.complete.analysis.json", True)
        else:
            assert active_seconds >= (args.seconds if args.pilot else max(1800, args.seconds)), (active_seconds, batch.error)
            assert batch.state is RecordAnalysisState.RUNNING, batch.state
            # Stop at a commit boundary so the new process has no interrupted search to repeat.
            stop_after = batch.analysis.processed_count

            def finalize_current():
                if batch.state is RecordAnalysisState.RUNNING and batch.analysis.processed_count > stop_after:
                    batch.stop(release_engine=True)

            batch.changed.connect(finalize_current)
            wait(lambda: batch.state is RecordAnalysisState.PAUSED and not batch.busy, batch.error, 40)
            batch.changed.disconnect(finalize_current)
            assert 12 < batch.analysis.processed_count < replay.total_plies, batch.analysis.processed_count
            verify_commands(trace, replay, 0, batch.analysis.processed_count - 1, settings)
            files(window, archive, True)
            saved = load_record_analysis(archive, replay)
            assert saved.positions == batch.analysis.saved_results() and saved.engine == batch.archive_engine
        stats = check_rows(batch.analysis)
        assert not stats["status"].get("failed")
        assert hash_file(kifu) == original
        assert not panel._pv_timer.isActive()
        emit("soak_result", active_seconds=active_seconds, navigation=changes, engines=len(trace.processes),
             protocol=dict(trace.counts), first_ply=first, **stats)
    trace.check_closed()
    gc.collect()
    assert not list(args.out.glob(".roku-analysis-*.tmp"))
    emit("cleanup", memory=process_memory(os.getpid()), engine_residue=0, temporary_residue=0)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("soak-save", "soak-resume"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--plies", type=int, default=249)
    parser.add_argument("--movetime", type=int, default=8500)
    parser.add_argument("--seconds", type=int, default=1805)
    parser.add_argument("--affinity", type=lambda text: int(text, 0))
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    set_affinity(args.affinity)
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    soak(args, args.mode == "soak-resume")


if __name__ == "__main__":
    main()
