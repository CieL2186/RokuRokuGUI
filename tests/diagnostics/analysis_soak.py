"""Run real 66-shogi analysis through MainWindow and record timing and ownership."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import ExitStack
import ctypes as c
from ctypes import wintypes as w
import gc
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import enumerate as python_threads
from time import monotonic
import tracemalloc
from unittest.mock import patch

from stage4_runtime import kernel, process_memory, same_process, thread_counts

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QEventLoop, QSettings, QTimer, Qt, qVersion
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, run_events_for, wait_for_qt
from source.controller.analysis_controller import AnalysisEngine, AnalysisState
from source.core.move import Move
from source.engine.ai_worker import AIWorker
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.gui.kifu_dialogs import SaveChoice
from source.gui.main_window import MainWindow
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from test_analysis_session import history_replay


def hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def set_affinity(mask):
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.SetProcessAffinityMask.argtypes = [w.HANDLE, c.c_size_t]
    kernel.SetProcessAffinityMask.restype = w.BOOL
    if mask is not None and not kernel.SetProcessAffinityMask(kernel.GetCurrentProcess(), mask):
        raise c.WinError(c.get_last_error())


def precise_timer(interval, slot):
    timer = QTimer()
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.setInterval(interval)
    timer.timeout.connect(slot)
    return timer


def distribution(histogram):
    values = sorted(histogram.items())
    count = sum(histogram.values())
    result = {"count": count}
    if not count:
        return result
    for label, threshold in (("p50_ms", 0.50), ("p95_ms", 0.95), ("p99_ms", 0.99), ("max_ms", 1.0)):
        seen = 0
        for value, frequency in values:
            seen += frequency
            if seen >= threshold * count:
                result[label] = value / 10
                break
    return result


class ProtocolTrace:
    def __init__(self, emit):
        self.emit = emit
        self.processes = {}
        self.active = {}
        self.counts = Counter()
        self.errors = []
        self.last_go = None

    def started(self, worker):
        pid = worker._process.process_id
        sample = process_memory(pid)
        assert sample is not None, pid
        self.processes[pid] = sample["created_100ns"]
        self.emit("engine_started", pid=pid)

    def sent(self, worker, command):
        pid = worker._process.process_id
        if command.startswith("position "):
            if pid in self.active:
                self.errors.append("position arrived before the prior bestmove")
            self.counts["position"] += 1
        elif command.startswith("go "):
            if pid in self.active:
                self.errors.append("two searches overlapped")
            self.active[pid] = False
            self.last_go = monotonic()
            self.counts["go"] += 1
        elif command == "stop":
            if pid not in self.active or self.active[pid]:
                self.errors.append("stop was repeated or had no matching search")
            self.active[pid] = True
            self.counts["stop"] += 1
        elif command == "quit":
            if pid in self.active:
                self.errors.append("quit preceded bestmove")
            self.counts["quit"] += 1
        elif command not in ("usi", "isready", "usinewgame") and not command.startswith("setoption "):
            self.errors.append(f"unexpected command: {command}")
        self.emit("command", pid=pid, command=command)

    def received(self, worker, line):
        if line.startswith("info "):
            self.counts["info"] += 1
        elif line.startswith("bestmove "):
            pid = worker._process.process_id
            if pid not in self.active:
                self.errors.append("bestmove had no matching search")
            stopped = self.active.pop(pid, None)
            self.counts["bestmove"] += 1
            self.emit("bestmove", pid=pid, stopped=stopped, line=line)

    def check(self):
        assert not self.errors, self.errors


def observed_workers(trace):
    original_start, original_send, original_read = AIWorker._on_started, AIWorker._send, AIWorker._on_stdout

    def started(worker):
        if worker.side == "analysis":
            trace.started(worker)
        return original_start(worker)

    def send(worker, command, **kwargs):
        result = original_send(worker, command, **kwargs)
        if result and worker.side == "analysis":
            trace.sent(worker, command)
        return result

    def read(worker, line):
        if worker.side == "analysis":
            trace.received(worker, line)
        return original_read(worker, line)

    stack = ExitStack()
    stack.enter_context(patch.object(AIWorker, "_on_started", started))
    stack.enter_context(patch.object(AIWorker, "_send", send))
    stack.enter_context(patch.object(AIWorker, "_on_stdout", read))
    return stack


def wait(predicate, description, seconds=12):
    assert wait_for_qt(predicate, seconds=seconds), description


def baseline_of(window):
    game = window.controller
    saves = window.file_actions.saves
    return (game.capture_match_record(), game.match_clock.snapshot_remaining(), game.match_clock.current_side,
            game.game_result, game.evaluation_history(), window._replay.ply, window._replay.prepared.source,
            (saves.accepted, saves.duplicates, saves.unaccepted, saves.auto_running, saves.auto_waiting))


def touch_board(window, position, move):
    if move.is_drop:
        stand = window.black_hand_stand if position.side_to_move == "black" else window.white_hand_stand
        stand.hand_piece_clicked.emit(position.side_to_move, move.drop_piece)
    else:
        window.board_widget.square_clicked.emit(move.from_square)
    window.board_widget.square_clicked.emit(move.to_square)
    if window.promotion_widget.isVisible():
        (window.promote_button if move.promote else window.no_promote_button).click()


class Interaction:
    anchors = (9, 11, 12, 13, 16, 20, 30)

    def __init__(self, window, trace, timings, engine):
        self.window, self.trace, self.timings, self.engine = window, trace, timings, engine
        self.phase = "seek"
        self.changed_at = monotonic()
        self.last_go = trace.last_go
        self.counts = Counter()
        self.started_at = self.changed_at
        self.settings = AnalysisSearchSettings(AnalysisSearchMode.MOVETIME, 160, 8)

    def change(self, phase):
        self.phase = phase
        self.started_at = monotonic()

    def advance(self):
        w = self.window
        controller = w.analysis_controller
        study = w._analysis
        sid = study.session.current.identity
        result = study.result()
        if result is not None:
            assert result.update.snapshot.context.analysis_position_id == sid
            assert len(result.update.snapshot.candidates) <= controller.capabilities.candidate_count
        assert monotonic() - self.started_at < 10, (self.phase, sid, controller.state, controller.error)

        if self.phase == "seek":
            index = self.counts["cycle"] % len(self.anchors)
            anchor = self.anchors[index]
            self.changed_at, self.last_go = monotonic(), self.trace.last_go
            for ply in (anchor + 1, anchor + 2, anchor):
                w._seek_analysis("元棋譜", ply)
                if (shown := study.result()) is not None:
                    assert shown.update.snapshot.context.analysis_position_id == study.session.current.identity
            assert not study.session.variation
            self.counts["seek"] += 3
            self.change("play")
        elif self.phase == "play" and result is not None and result.update.snapshot.candidates:
            assert self.trace.last_go != self.last_go
            self.timings["seek_to_go"][round((self.trace.last_go - self.changed_at) * 10000)] += 1
            self.timings["seek_to_info"][round((monotonic() - self.changed_at) * 10000)] += 1
            position = study.session.current.position.to_position()
            choices = tuple(position.iter_legal_moves())
            move = next((move for move in choices if move.drop_piece in ("R", "B")), choices[0])
            touch_board(w, position, move)
            assert study.session.variation == (move,)
            self.counts["hypothetical"] += 1
            self.change("preview")
        elif self.phase == "preview" and w.analysis_panel.preview_button.isEnabled():
            snapshot = w.analysis_panel._snapshot
            if snapshot is None or snapshot.context.analysis_position_id != sid:
                return
            w.analysis_panel.preview_button.click()
            preview = study.preview
            if preview is None:
                return
            if not preview.steps:
                self.counts["empty_pv"] += 1
                study.leave_preview()
                w._redraw_analysis()
                return
            self.changed_at = monotonic()
            self.counts["pv_open"] += 1
            for _ in range(min(2, len(preview.steps))):
                w.analysis_navigation.next_button.click()
            assert study.preview is preview
            self.change("adopt")
        elif self.phase == "adopt" and controller.state is AnalysisState.STOPPED:
            self.timings["preview_stop"][round((monotonic() - self.changed_at) * 10000)] += 1
            preview, ply = study.preview, study.preview_ply
            expected = preview.position_at(ply)
            old_length = len(study.session.variation)
            w.analysis_navigation.adopt_button.click()
            assert study.preview is None and study.session.current.position == expected
            assert len(study.session.variation) == old_length + ply
            self.counts["pv_adopt"] += 1
            self.change("confirm")
        elif self.phase == "confirm":
            if not study.session.current.has_legal_moves:
                assert result is None and study.session.availability().target is None
            elif result is None or not result.update.snapshot.candidates:
                return
            self.counts["cycle"] += 1
            if self.counts["cycle"] % 5 == 0:
                w._stop_analysis()
                self.changed_at = monotonic()
                self.change("stopped")
            else:
                self.change("seek")
        elif self.phase == "stopped" and controller.state is AnalysisState.STOPPED:
            self.timings["explicit_stop"][round((monotonic() - self.changed_at) * 10000)] += 1
            self.last_go = self.trace.last_go
            w._seek_analysis("元棋譜", 13)
            assert study.result() is None and not controller.auto_search
            self.change("restart")
        elif self.phase == "restart":
            assert self.trace.last_go == self.last_go and study.result() is None
            if self.counts["cycle"] % 10 == 0:
                value = 220 if self.settings.value == 160 else 160
                self.settings = AnalysisSearchSettings(AnalysisSearchMode.MOVETIME, value, 8)
                with patch.object(w, "_choose_analysis_settings", return_value=(self.engine, self.settings)):
                    w._configure_analysis()
                self.counts["reconfigure"] += 1
            w._start_analysis()
            self.counts["manual_restart"] += 1
            self.change("seek")


def run(args, log):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    set_affinity(args.affinity)
    origin = monotonic()

    def emit(event, **values):
        print(json.dumps({"event": event, "at": round(monotonic() - origin, 6), **values}, ensure_ascii=False),
              file=log, flush=True)

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/meiryo.ttc"
    if font.is_file() and QFontDatabase.addApplicationFont(str(font)) >= 0:
        app.setFont(QFont("Meiryo UI", 9))
    trace = ProtocolTrace(emit)
    timings = {name: Counter() for name in ("qt_tick", "seek_to_go", "seek_to_info", "preview_stop", "explicit_stop")}
    emit("configuration", scenarios=args.case, seconds=args.seconds, affinity=args.affinity, qt=qVersion(),
         pid=os.getpid(), engine=str(args.engine), engine_sha256=hash_file(args.engine),
         eval_sha256=hash_file(args.engine.parent / "eval/nn.bin"), sample_interval=5, tick_ms=25)
    error = []
    with TemporaryDirectory(prefix="roku-analysis-soak-") as directory, observed_workers(trace):
        root = Path(directory)
        path = root / "original.ki2"
        save_ki2(Ki2SavePlan(history_replay(games_plies=32).prepared.source, path, Ki2OutputFormat.ENRICHED))
        window = MainWindow(kifu_settings=QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat))
        window.resize(1180, 780)
        window.show()
        game = window.controller
        game.new_game_from_settings({"black_player": "Human", "white_player": "Human", "time_mode": "main_time",
                                     "main_time_min": 5, "show_game_result": False})
        assert game.submit_human_move(Move(None, "1f", drop_piece="N"))
        game.interrupt_match()
        assert window.request_file_replay(path)
        wait(lambda: window._replay is not None and window.analysis_action.isEnabled(), "open original record")
        window.seek_replay(16)
        original = baseline_of(window)
        gui_threads_before = thread_counts([os.getpid()])
        engine = AnalysisEngine(str(args.engine))
        search = (AnalysisSearchSettings(AnalysisSearchMode.INFINITE, multipv=8) if args.case == "infinite"
                  else AnalysisSearchSettings(AnalysisSearchMode.MOVETIME, 160, 8))
        with patch.object(window, "_choose_analysis_settings", return_value=(engine, search)):
            assert window.request_analysis()
        controller = window.analysis_controller
        wait(lambda: (result := window._analysis.result()) is not None and result.update.snapshot.candidates,
             f"first candidate: {controller.error}")
        if args.allocations:
            tracemalloc.start(3)
            gc.collect()
            before_allocations = tracemalloc.take_snapshot()
        started = last_tick = monotonic()
        fixed_position = window._analysis.session.current.identity
        fixed_search = window._analysis.result().request
        operations = Interaction(window, trace, timings, engine)
        measurement_loop = QEventLoop()
        emit("measurement_start", initial_pid=controller.pid, first_search=fixed_search.search_id)

        def sample():
            pid = controller.pid
            counts = thread_counts([os.getpid(), pid] if pid is not None else [os.getpid()])
            emit("resources", elapsed=monotonic() - started, gui=process_memory(os.getpid()),
                 engine=process_memory(pid) if pid is not None else None, engine_pid=pid, threads=counts,
                 status=controller.state.name, protocol=dict(trace.counts), operations=dict(operations.counts))

        def tick():
            nonlocal last_tick
            now = monotonic()
            timings["qt_tick"][round((now - last_tick) * 10000)] += 1
            last_tick = now

        def drive():
            try:
                trace.check()
                assert controller.error is None, controller.error
                if monotonic() - started >= args.seconds:
                    measurement_loop.quit()
                elif args.case == "infinite":
                    result = window._analysis.result()
                    assert controller.state is AnalysisState.SEARCHING and result is not None
                    assert result.request == fixed_search and result.update.reply is None
                    assert window._analysis.session.current.identity == fixed_position
                    assert trace.counts["go"] == 1 and trace.counts["stop"] == 0
                    if (candidate_count := len(result.update.snapshot.candidates)) > operations.counts["max_candidates"]:
                        operations.counts["max_candidates"] = candidate_count
                else:
                    operations.advance()
            except Exception as exc:
                error.append(exc)
                emit("error", detail=repr(exc), phase=operations.phase, state=controller.state.name)
                measurement_loop.quit()

        timers = [precise_timer(25, tick), precise_timer(40, drive), precise_timer(5000, sample)]
        sample()
        for timer in timers:
            timer.start()
        try:
            measurement_loop.exec()
        finally:
            for timer in timers:
                timer.stop()
        elapsed = monotonic() - started
        sample()
        if args.allocations:
            gc.collect()
            after_allocations = tracemalloc.take_snapshot()
            growth = after_allocations.compare_to(before_allocations, "lineno")
            trace_bytes = sum(item.size_diff for item in growth)
            emit("python_allocations", retained_delta_bytes=trace_bytes,
                 retained_source_delta_bytes=sum(item.size_diff for item in growth
                                                 if Path(item.traceback[0].filename).is_relative_to(ROOT / "source")),
                 top=[dict(location=str(item.traceback[0]), bytes=item.size_diff, blocks=item.count_diff)
                      for item in growth[:12]])
            tracemalloc.stop()
        assert elapsed >= args.seconds or error
        if not error:
            assert operations.counts["pv_adopt"] > 0 if args.case == "interactive" else trace.counts["go"] == 1
        cleanup_started = monotonic()
        if window._analysis is not None:
            window.leave_analysis()
            wait(lambda: window._analysis is None and not controller.busy, "leave and reap")
        assert baseline_of(window) == original

        # Save through the same file action while a real hypothetical variation is on screen.
        if not error:
            with patch.object(window, "_choose_analysis_settings", return_value=(engine, search)):
                assert window.request_analysis()
            study = window._analysis
            assert study.session.apply_move(next(study.session.current.position.to_position().iter_legal_moves()))
            copy = root / "copy.ki2"
            with patch.object(window.file_actions.dialogs, "choose_save",
                              return_value=SaveChoice(str(copy), Ki2OutputFormat.ENRICHED)):
                assert window.file_actions.save()
                wait(lambda: copy.exists() and not window.file_actions.saves.busy, "save original while analysing")
            assert load_ki2(copy).record == load_ki2(path).record
            window.leave_analysis()
            wait(lambda: window._analysis is None and not controller.busy, "reap the save check")
            assert baseline_of(window) == original

        window.close()
        wait(lambda: not window.isVisible() and not controller.busy and not window.analysis_panel.busy,
             "close window and both worker types")
        assert not any(timer.isActive() for timer in (controller._debounce, controller._reaper, window._search_timer,
                                                      window.clock_timer, window._close_retry))
        survivors = [pid for pid, creation in trace.processes.items() if same_process(pid, creation) is not None]
        trace.check()
        assert not trace.active and not survivors
        destroy_widgets(window, window.debug_window)
        run_events_for(50)
        relevant_threads = [thread.name for thread in python_threads()
                            if thread.name.startswith(("analysis-pv-notation", "pv-notation", "ki2-replay", "ki2-save"))]
        assert not relevant_threads, relevant_threads
        emit("summary", seconds=elapsed, operations=dict(operations.counts), protocol=dict(trace.counts),
             timings={name: distribution(hist) for name, hist in timings.items()},
             processes=len(trace.processes), survivors=survivors, gui_threads_before=gui_threads_before,
             gui_threads_after=thread_counts([os.getpid()]), relevant_threads=relevant_threads,
             cleanup_seconds=monotonic() - cleanup_started, error=str(error[0]) if error else None)
        if error:
            raise error[0]


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=("infinite", "interactive"))
    parser.add_argument("engine", type=lambda value: Path(value).resolve())
    parser.add_argument("out", type=Path)
    parser.add_argument("--seconds", type=float, default=1805)
    parser.add_argument("--affinity", type=lambda value: int(value, 0))
    parser.add_argument("--allocations", action="store_true", help="Collect Python allocations in a separate probe")
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as output:
        run(args, output)
