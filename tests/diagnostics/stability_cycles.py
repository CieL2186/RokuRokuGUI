"""Repeat the same match, study, archive and layout operations in a single GUI."""
from collections import Counter, defaultdict
from contextlib import ExitStack
import gc
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from time import perf_counter
import tracemalloc
from unittest.mock import patch

from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from qt_test_support import destroy_widgets, wait_for_qt
from record_analysis_stage5 import files as archive_io
from source.controller.analysis_controller import AnalysisEngine
from source.controller.record_analysis_controller import RecordAnalysisState
from source.engine.engine_transport import AnalysisTransport
from source.engine.match_transport import MatchTransport
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings, SearchMode, SearchSettings
from source.gui.main_window import MainWindow
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from source.kifu.record_analysis_file import load_record_analysis
from source.kifu.record_analysis import RecordAnalysisRange, RecordAnalysisScope
from stability_stats import stats
from stability_worker import write
from stage4_runtime import process_memory, same_process, thread_counts
from test_analysis_session import history_replay
from test_analysis_gui import analysis_palette


class Session:
    def __init__(self, window, engine, root, log, timed_match):
        self.timed_match = timed_match
        self.window = window
        self.game = window.controller
        self.engine = AnalysisEngine(engine)
        self.root = root
        self.log = log
        self.counts = Counter()
        self.timings = defaultdict(list)
        self.pids = {}
        self.phase = "initial"
        self.start = perf_counter()

    def wait(self, predicate, label):
        assert wait_for_qt(predicate, seconds=20), (label, self.game._status_text)

    def observe(self, scope):
        for cls in (MatchTransport, AnalysisTransport):
            original = cls._wire

            def log(transport, direction, line, stamp, fn=original):
                pid = transport.process_id
                if direction == ">" and line == "usi":
                    self.pids[pid, process_memory(pid)["created_100ns"]] = stamp
                    self.counts["started"] += 1
                if direction == ">" and line.startswith("go "):
                    self.counts[self.phase + "_go"] += 1
                if direction == "<" and line.startswith("bestmove "):
                    self.counts["bestmove"] += 1
                if direction == ">" or line.startswith("bestmove "):
                    print(json.dumps(dict(event="wire", pid=pid, phase=self.phase, line=line, stamp=stamp)),
                          file=self.log, flush=True)
                fn(transport, direction, line, stamp)

            scope.enter_context(patch.object(cls, "_wire", log))

    def sample(self, stage):
        w = self.window
        app = QApplication.instance()
        gui = process_memory(os.getpid())
        engines = [value for pid, birth in tuple(self.pids) if (value := same_process(pid, birth))]
        tracked = gc.get_objects()
        objects = Counter(type(o).__name__ for o in tracked if type(o).__module__.startswith("source."))
        object_count = len(tracked)
        del tracked
        data = dict(event="sample", stage=stage, elapsed=perf_counter() - self.start, cycle=self.counts["cycles"],
                    gui=gui, engines=engines, threads=thread_counts([os.getpid()])[os.getpid()],
                    workers=[t.name for t in threading.enumerate()], widgets=len(app.allWidgets()), objects=objects)
        data["gc_objects"] = object_count
        data["allocated_blocks"] = sys.getallocatedblocks()
        if tracemalloc.is_tracing():
            data["python_bytes"], data["python_peak"] = tracemalloc.get_traced_memory()
            data["tracer_bytes"] = tracemalloc.get_tracemalloc_memory()
        if isValid(w):
            data["timers"] = sum(t.isActive() for t in w.findChildren(QTimer))
            book = w.debug_window.journal
            data["log"] = dict(rows=book.size[0], bytes=book.size[1], index=len(book._index),
                               index_bytes=book.index_bytes)
            data["history"] = len(self.game.position.move_history)
        print(json.dumps(data), file=self.log, flush=True)
        return data

    def reflow(self, panel, selection):
        window = self.window
        state = selection()
        start = perf_counter()
        window.resize(640, 420)
        QApplication.processEvents()
        assert window._compact
        window.panel_button.click()
        window.panel_button.click()
        window.resize(1120, 790)
        window.flip_board_action.trigger()
        QApplication.processEvents()
        assert panel.isVisible() and window.board_widget.isVisible()
        assert selection() == state
        assert not window.grab().isNull()
        self.timings["reflow"].append((perf_counter() - start) * 1000)
        self.counts["reflows"] += 1

    def match(self):
        self.phase = "match"
        w, game = self.window, self.game
        limit = SearchSettings(SearchMode.NODES, 12000)
        game.new_game_from_settings(dict(black_player="AI", white_player="AI", black_engine_path=self.engine.path,
                                         white_engine_path=self.engine.path, ai_move_min_ms=0,
                                         time_mode="main_time" if self.timed_match else "none", main_time_min=5,
                                         black_search_settings=limit, white_search_settings=limit, show_game_result=False))
        self.wait(lambda: len(game.position.move_history) >= 14, "battle")
        assert game.pause_match()
        self.wait(lambda: game.match_controller.is_paused, "pause")
        before = game.match_clock.snapshot_remaining()
        self.sample("paused")
        panel = w.search_panel
        if not w.search_info_action.isChecked():
            w.search_info_action.trigger()
        panel.expand.setChecked(True)
        panel.tabs.setCurrentIndex(1)
        panel.graph_mode.setCurrentIndex(0)
        self.wait(lambda: panel.graph.canvas.data and panel.graph.canvas.data.history.points, "graph")
        panel.graph._show_point(panel.graph.canvas.data.history.points[0])
        for mode in (1, 2, 0):
            panel.graph_mode.setCurrentIndex(mode)
        self.reflow(panel, lambda: (game.position.repetition_key(), w.move_list_widget.currentRow(),
                                    panel.graph.selection.context))
        assert game.match_clock.snapshot_remaining() == before
        assert game.resume_match()
        self.wait(lambda: len(game.position.move_history) >= 20 or game.match_controller.is_ended(), "resume")
        if not game.match_controller.is_ended():
            game.interrupt_match()
        self.wait(lambda: game.match_controller.is_ended() and not game._engines, "match cleanup")
        if self.timed_match:
            assert all(0 < value < 300_000 for value in game.match_clock.remaining_ms.values())
        self.counts["plies"] += len(game.position.move_history)
        self.sample("match-ended")
        self.wait(lambda: w._current_replay_unavailable() is None, "replay guard")
        assert w.request_current_replay()
        self.wait(lambda: w._replay is not None, "replay")

    def record(self, options):
        w = self.window
        w.seek_replay(13)
        assert w.show_record_analysis()
        QApplication.processEvents()
        self.phase = "record"
        batch, panel = w.record_analysis_controller, w.record_analysis_panel
        replay = w._replay.prepared
        bounds = RecordAnalysisRange(RecordAnalysisScope.RANGE, 11, 14)
        assert batch.open(replay, self.engine, selection=bounds, settings=options)
        self.wait(lambda: batch.analysis.processed_count >= 1, "analysis start")
        panel.stop_button.click()
        self.wait(lambda: batch.state is RecordAnalysisState.PAUSED, "pause analysis")
        before = batch.analysis.saved_results()
        assert 0 < len(before) < 4
        archive = self.root / "partial.analysis.json"
        archive_io(w, archive, True)
        assert load_record_analysis(archive, replay).positions == before
        archive_io(w, archive, False)
        assert batch.analysis.saved_results() == before
        with patch.object(w, "_choose_record_resume_engine", return_value=self.engine):
            panel.resume_button.click()
        self.sample("record-running")
        w.seek_replay(12)
        self.reflow(panel, lambda: (id(batch.analysis), w._replay.ply, panel.table.currentIndex().row(),
                                     panel.graph.selected, panel.graph_mode.currentIndex()))
        self.wait(lambda: batch.state is RecordAnalysisState.COMPLETE and not batch.busy, "analysis finish")
        assert batch.analysis.processed_count == 4
        self.counts["positions"] += 4
        self.sample("record-ended")

    def study(self, options):
        w = self.window
        batch = w.record_analysis_controller
        saved = batch.analysis.saved_results() if batch.analysis is not None else None
        self.phase = "study"
        w.seek_replay(14)
        with patch.object(w, "_choose_analysis_settings", return_value=(self.engine, options)):
            assert w.request_analysis()
        self.wait(lambda: w.analysis_panel.preview_button.isEnabled() and w.analysis_panel._batch_ready, "PV ready")
        w.analysis_panel.preview_button.click()
        self.wait(lambda: w._analysis.preview is not None, "PV preview")
        w.analysis_navigation.next_button.click()
        self.reflow(w.analysis_panel, lambda: (w._analysis.preview, w._analysis.preview_ply,
                                                w.analysis_panel.table.currentRow()))
        self.wait(lambda: w.analysis_controller.state.name == "STOPPED", "stop after PV")
        w.analysis_navigation.adopt_button.click()
        for ply in (11, 12, 15, 14):
            w._seek_analysis("元棋譜", ply)
        self.wait(lambda: w.analysis_controller.state.name == "SEARCHING", "active study")
        self.sample("study-running")
        w.leave_analysis()
        self.wait(lambda: w._analysis is None and not w.analysis_controller.busy, "leave study")
        assert (batch.analysis.saved_results() if batch.analysis is not None else None) == saved
        assert w._replay.ply == 14
        self.sample("study-ended")

    def pressure(self, fixture, expected):
        from analysis_stress import DEPTH, HERE, enter, open_record
        from source.controller.analysis_controller import AnalysisState

        w = self.window
        self.phase = "dense"
        open_record(w, fixture / "long.ki2", 16)
        assert w.show_record_analysis()
        panel = w.record_analysis_panel
        panel.tabs.setCurrentIndex(0)
        start = perf_counter()
        archive_io(w, fixture / "dense.analysis.json", False)
        self.timings["dense_load"].append((perf_counter() - start) * 1000)
        assert w.record_analysis_controller.analysis.saved_results() == expected
        for mode in (0, 1):
            panel.graph_mode.setCurrentIndex(mode)
            for ply in (16, 2000, 5000):
                w.seek_replay(ply)
                assert panel.graph.selected == panel.table.currentIndex().row() == ply
                assert not panel.graph.grab().isNull()
        panel.tabs.setCurrentIndex(1)
        self.reflow(panel, lambda: (w._replay.ply, panel.table.currentIndex().row(), panel.graph.selected))
        self.sample("dense")
        self.counts["dense"] += 1
        self.finish_cycle()

        self.phase = "study"
        open_record(w, self.root / "original.ki2", 16)
        engine = AnalysisEngine(sys._base_executable, ("-u", str(HERE / "analysis_flood_engine.py"),
                                                       "mixed", "distinct"))
        enter(w, engine, DEPTH)
        panel = w.analysis_panel
        ctrl = w.analysis_controller
        self.wait(lambda: ctrl.state is AnalysisState.COMPLETE and panel.table.rowCount() == 8
                  and panel._batch_ready, "long PV")
        candidates = ctrl.result().update.snapshot.candidates
        assert len({c.analysis_sample.info.pv for c in candidates}) == 8
        assert all(len(row.moves) == 256 for row in panel._converted.values())
        assert len(panel._converted) == 8
        self.sample("long-pv")
        self.counts["long_pv"] += 1
        w.leave_analysis()
        self.wait(lambda: w._analysis is None and not ctrl.busy, "leave flood")
        self.finish_cycle()

    def finish_cycle(self):
        w = self.window
        batch = w.record_analysis_controller
        w.leave_replay(discard_confirmed=True)
        self.wait(lambda: w._replay is None and not batch.busy, "close record")
        assert not any(same_process(pid, birth) for pid, birth in self.pids)
        self.counts["reaped"] += len(self.pids)
        self.pids.clear()


def cycles(task, out, engine):
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    app.setPalette(analysis_palette(False))
    with TemporaryDirectory() as temp, ExitStack() as scope, (out / "events.jsonl").open("x", encoding="utf-8") as log:
        root = Path(temp)
        kifu = root / "original.ki2"
        save_ki2(Ki2SavePlan(history_replay(games_plies=32).prepared.source, kifu, Ki2OutputFormat.ENRICHED))
        original = kifu.read_bytes()
        w = MainWindow(kifu_settings=QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat))
        scope.enter_context(patch.object(w.file_actions.dialogs, "confirm", return_value=True))
        w.resize(1120, 790)
        w.show()
        app.processEvents()
        session = Session(w, engine, root, log, task.get("timed_match", False))
        session.observe(scope)
        if task.get("dense"):
            from source.kifu.ki2_reader import load_ki2
            from source.kifu.replay import prepare_replay
            fixture = Path(task["dense"])
            replay = prepare_replay(load_ki2(fixture / "long.ki2"))
            expected = load_record_analysis(fixture / "dense.analysis.json", replay).positions
            assert len(expected) == 4985
        workload = task.get("workload", task["kind"])
        options = AnalysisSearchSettings(AnalysisSearchMode.MOVETIME, 120, 2)
        if task["kind"] == "memory" or task.get("trace"):
            tracemalloc.start(1)
        timer = QTimer(w, interval=25)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        previous = perf_counter()

        def heartbeat():
            nonlocal previous
            now = perf_counter()
            session.timings["ticks"].append((now - previous) * 1000)
            previous = now

        timer.timeout.connect(heartbeat)
        timer.start()
        session.sample("initial")
        start = perf_counter()
        try:
            while (session.counts["cycles"] < task["rounds"] if "rounds" in task
                   else perf_counter() - start < task["seconds"]):
                if workload in ("mixed", "match"):
                    session.match()
                else:
                    assert w.request_file_replay(kifu)
                    session.wait(lambda: w._replay is not None and w._replay_request is None, "open replay")
                    assert kifu.read_bytes() == original
                if workload not in ("match", "study"):
                    session.record(options)
                if workload not in ("match", "record"):
                    session.study(options)
                session.finish_cycle()
                if task.get("dense"):
                    session.pressure(fixture, expected)
                session.counts["cycles"] += 1
                if session.counts["cycles"] % 10 == 0:
                    gc.collect()
                session.sample("cycle")
        finally:
            elapsed = perf_counter() - start
            timer.stop()
            if session.game._engines:
                session.game.interrupt_match()
            w.close()
            session.wait(lambda: not w.isVisible() and not session.game._engines
                         and not w.analysis_controller.busy and not w.record_analysis_controller.busy, "closing")
            session.wait(lambda: not any(t.isActive() for t in w.findChildren(QTimer)), "timer cleanup")
            gc.collect()
            session.sample("closed")
            destroy_widgets(w, w.debug_window)
            gc.collect()
            final = session.sample("destroyed")
            tracemalloc.stop()
        assert not isValid(w) and not final["widgets"] and not final["engines"]
        assert elapsed >= task.get("seconds", 0)
        if "rounds" in task:
            assert session.counts["cycles"] == task["rounds"]
        assert session.counts["started"] == session.counts["reaped"]
        assert sum(session.counts[phase + "_go"] for phase in ("match", "study", "record")) == session.counts["bestmove"]
        write(out / "samples.json", session.timings)
        return dict(seconds=elapsed, counts=session.counts, final=final, required=["events.jsonl", "samples.json"],
                    metrics={k: stats(v) for k, v in session.timings.items()})
