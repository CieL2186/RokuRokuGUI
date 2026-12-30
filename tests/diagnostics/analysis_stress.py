"""Exercise analysis entry/exit, file formats and retained engine/GUI data."""

from argparse import ArgumentParser
from collections import Counter
import json
import os
from pathlib import Path
import signal
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from analysis_soak import (ProtocolTrace, baseline_of, distribution, observed_workers, precise_timer,
                           set_affinity, touch_board, wait)
from stage4_runtime import process_memory, same_process, thread_counts

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, run_events_for
from source.controller.analysis_controller import AnalysisEngine, AnalysisState
from source.controller.match_controller import GameState
from source.core.move import Move
from source.engine.search_info import CompleteInfoBuffer, SearchMailbox, SearchPosition
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.engine_transport import AnalysisTransport
from source.gui.kifu_dialogs import SaveChoice
from source.gui.main_window import MainWindow
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, PlacementOutputFormat, save_ki2
from test_analysis_gui import ENGINE, history_replay
from test_ki2_reader import standard_document
from test_placement_files import placement_capture
from test_placement_record import standard_moves


HERE = Path(__file__).resolve().parent
DEPTH = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 3, 8)
INFINITE = AnalysisSearchSettings(AnalysisSearchMode.INFINITE, multipv=8)


def create_inputs(root):
    v2, rrkifu, old = (root / name for name in ("v2.ki2", "part.rrkifu", "old.ki2"))
    save_ki2(Ki2SavePlan(history_replay(games_plies=32).prepared.source, v2, Ki2OutputFormat.ENRICHED))
    save_ki2(Ki2SavePlan(placement_capture(standard_moves()[:11]), rrkifu, PlacementOutputFormat.JSON))
    old.write_bytes(standard_document(moves="▲６四歩 △１三歩").encode("cp932"))
    return v2, rrkifu, old


def open_record(window, path, at):
    assert window.request_file_replay(path)
    wait(lambda: window._replay is not None and window._replay_request is None, f"load {path.name}")
    window.seek_replay(at)
    assert window._replay.ply == at


def enter(window, engine, settings):
    with patch.object(window, "_choose_analysis_settings", return_value=(engine, settings)):
        assert window.analysis_action.isEnabled()
        window.analysis_action.trigger()
    assert window._analysis is not None
    return window._analysis


def track_time(histogram, started):
    histogram[round((perf_counter() - started) * 10000)] += 1


def cycles(window, paths, material, root, trace, emit, count, use_material):
    ctrl = window.analysis_controller
    saves = window.file_actions.saves
    autosave_dir = root / "auto"
    autosave_dir.mkdir()
    live = window.controller
    live.new_game_from_settings({
        "black_player": "Human", "white_player": "AI", "white_engine_path": str(material),
        "time_mode": "none", "show_game_result": False,
        "autosave": AutosaveSettings(enabled=True, directory=autosave_dir, interrupted=True),
    })
    wait(lambda: live.match_controller.state is GameState.WAIT_HUMAN, "ordinary engine ready")
    assert live.submit_human_move(Move(None, "1f", drop_piece="N"))
    wait(lambda: len(live.match_controller.position.get_move_history()) == 2, "ordinary Material move")
    live.interrupt_match()
    wait(lambda: not saves.busy and not live._engines, "ordinary autosave and engine reap")
    original_auto = tuple((file.name, file.read_bytes()) for file in autosave_dir.iterdir())
    assert saves.accepted == 1 and len(original_auto) == 1 and live.evaluation_history().points
    live_position = SearchPosition.capture(live.match_controller.position)

    elapsed = {key: Counter() for key in ("enter_to_candidates", "live_stop", "leave_and_reap")}
    categories = Counter()
    for index in range(count):
        path, ply = ((paths[0], 0), (paths[0], 16), (paths[1], 11), (paths[2], 1))[index % 4]
        open_record(window, path, ply)
        original = baseline_of(window)
        source = window._replay.prepared.source
        if use_material:
            engine = AnalysisEngine(str(material))
        else:
            engine = AnalysisEngine(sys._base_executable, ("-u", str(ENGINE), str(root / "mock.usi"),
                                                           str(root / "unused.gate"), "normal"))
        search = INFINITE if index % 4 in (1, 2) else DEPTH
        started = perf_counter()
        study = enter(window, engine, search)
        panel = window.analysis_panel
        wait(lambda: panel.table.rowCount() > 0 and (not use_material or ctrl.capabilities is not None),
             f"first {path.name}:{ply}: {ctrl.state} {ctrl.error}")
        track_time(elapsed["enter_to_candidates"], started)
        pid = ctrl.pid
        assert pid is not None
        assert set(trace.active) <= {pid}
        assert ctrl.capabilities.candidate_count == 8
        assert 1 <= panel.table.rowCount() <= 8
        if index % 4 == 1:
            initial_go = trace.counts["go"]
            for destination in (11, 12, 13, 14, 17):
                window._seek_analysis("元棋譜", destination)
                assert study.result() is None and panel.table.rowCount() == 0
            wait(lambda: panel.table.rowCount() > 0, "retarget after burst")
            assert trace.counts["go"] == initial_go + 1 and ctrl.pid == pid
            assert study.result().update.snapshot.context.analysis_position_id == study.session.current.identity
            started = perf_counter()
            panel.stop_button.click()
            wait(lambda: ctrl.state is AnalysisState.STOPPED, "explicit stop of an active search")
            track_time(elapsed["live_stop"], started)
            previous_go = trace.counts["go"]
            window._seek_analysis("元棋譜", 14)
            run_events_for(110)
            assert trace.counts["go"] == previous_go and study.result() is None
            if index % 8 == 1:
                new_search = AnalysisSearchSettings(AnalysisSearchMode.INFINITE, multipv=3)
                with patch.object(window, "_choose_analysis_settings", return_value=(engine, new_search)):
                    panel.settings_button.click()
                wait(lambda: ctrl.state is AnalysisState.STOPPED and ctrl.pid is not None and ctrl.pid != pid,
                     "reconfigure stopped engine")
                assert same_process(pid, trace.processes[pid]) is None
                assert ctrl.capabilities.candidate_count == 3
                categories["reconfigure"] += 1
            panel.start_button.click()
            wait(lambda: panel.table.rowCount() > 0 and trace.counts["go"] == previous_go + 1, "manual start")
            categories["burst_stop_restart"] += 1
        if index % 4 == 2:
            wait(panel.preview_button.isEnabled, "RRKIFU placement PV")
            panel.preview_button.click()
            pv = study.preview
            assert pv is not None and len(pv.steps) > 0
            window.analysis_navigation.next_button.click()
            wait(lambda: ctrl.state is AnalysisState.STOPPED, "stop for preview")
            assert pv is study.preview
            assert pv.position_at(1).to_position().get_phase() == "対局"
            window.analysis_navigation.adopt_button.click()
            assert study.preview is None and study.session.current.position == pv.position_at(1)
            categories["rrkifu_pv_crossing"] += 1
        else:
            position = study.session.current.position.to_position()
            touch_board(window, position, next(position.iter_legal_moves()))
            assert len(study.session.variation) == 1
        if use_material and path.suffix == ".ki2":
            if index % 4 in (0, 3):
                wait(lambda: ctrl.state is AnalysisState.COMPLETE, "Material variation completed")
            else:
                wait(lambda: panel.table.rowCount() > 0, "Material battle variation")
        if index in (0, 3):
            dest = root / f"copy-{index}.ki2"
            fmt = Ki2OutputFormat.ENRICHED if index == 0 else Ki2OutputFormat.BASIC
            with patch.object(window.file_actions.dialogs, "choose_save", return_value=SaveChoice(str(dest), fmt)):
                assert window.file_actions.save()
            wait(lambda: dest.exists() and not saves.busy, "saved original")
            loaded = load_ki2(dest).record
            assert (loaded.moves, loaded.initial_position, loaded.placement) == (source.record.moves,
                                                                                 source.record.initial_position,
                                                                                 source.record.placement)
        started = perf_counter()
        panel.close_button.click()
        wait(lambda: window._analysis is None and not ctrl.busy, "leave session and wait for thread")
        track_time(elapsed["leave_and_reap"], started)
        trace.check()
        assert not trace.active and not ctrl._debounce.isActive()
        assert ctrl._worker is None and ctrl.pid is None
        assert baseline_of(window) == original and SearchPosition.capture(live.match_controller.position) == live_position
        categories[path.name] += 1
        if (index + 1) % 10 == 0:
            emit("entry_exit_checkpoint", cycles=index + 1, gui=process_memory(os.getpid()),
                 threads=thread_counts([os.getpid()]))
    assert original_auto == tuple((file.name, file.read_bytes()) for file in autosave_dir.iterdir())
    return dict(cycles=count, categories=categories, evaluation_points=len(live.evaluation_history().points),
                autosave_files=len(original_auto), timings={key: distribution(hist) for key, hist in elapsed.items()})


def flood(window, path, trace, emit, variant="original"):
    peaks, elapsed = Counter(), {}
    dropped = Counter()
    offer, publish, wire = CompleteInfoBuffer.offer, SearchMailbox.publish, AnalysisTransport._wire

    def observe_offer(buffer, text, **kwargs):
        accepted = offer(buffer, text, **kwargs)
        peaks["coalesced_rows"] = max(peaks["coalesced_rows"], len(buffer._batch))
        return accepted

    def observe_publish(mailbox, update):
        candidates = update.snapshot.candidates
        retained = {id(sample) for candidate in candidates
                    for sample in (candidate.latest_score, candidate.latest_pv, candidate.latest_pair) if sample is not None}
        peaks["model_samples"] = max(peaks["model_samples"], len(retained))
        publish(mailbox, update)

    def observe_wire(transport, direction, line, stamp):
        if direction == "oversized":
            assert line == "stdout"
            dropped[line] += 1
        wire(transport, direction, line, stamp)

    with (patch.object(CompleteInfoBuffer, "offer", observe_offer),
          patch.object(SearchMailbox, "publish", observe_publish),
          patch.object(AnalysisTransport, "_wire", observe_wire)):
        flood_waves(window, path, trace, emit, peaks, elapsed, variant)
    assert peaks == {"gui_rows": 8, "converting_ranks": 8, "coalesced_rows": 8, "model_samples": 24}
    assert dropped == {"stdout": 10}
    return {"waves": elapsed, "peaks": peaks, "discarded_stdout_lines": dropped["stdout"]}


def flood_waves(window, path, trace, emit, peaks, elapsed, variant):
    ctrl, panel = window.analysis_controller, window.analysis_panel
    for mode in ("complete", "mixed"):
        open_record(window, path, 16)
        engine = AnalysisEngine(sys._base_executable, ("-u", str(HERE / "analysis_flood_engine.py"), mode, variant))
        enter(window, engine, DEPTH)
        histogram, last_tick = Counter(), perf_counter()

        def tick():
            nonlocal last_tick
            tick_at = perf_counter()
            histogram[round((tick_at - last_tick) * 10000)] += 1
            last_tick = tick_at
            if (job := panel._pv._active) is not None:
                peaks["converting_ranks"] = max(peaks["converting_ranks"], len(job.requests))
            peaks["gui_rows"] = max(peaks["gui_rows"], panel.table.rowCount())

        timer = precise_timer(25, tick)
        timer.start()
        start_info, started = trace.counts["info"], perf_counter()
        try:
            for index in range(5):
                wait(lambda: ctrl.state is AnalysisState.COMPLETE and panel.table.rowCount() == 8
                     and panel._batch_ready, f"flood {mode} search {index}", seconds=45)
                candidates = ctrl.result().update.snapshot.candidates
                assert tuple(candidate.rank for candidate in candidates) == tuple(range(1, 9))
                first = candidates[0]
                assert len(first.latest_pv.info.pv) == 256 and first.latest_pv.info.pv_truncated
                assert first.latest_score.info.score.token == "400" and first.latest_pair.info.score.token == "1"
                assert first.display_sample is first.latest_pair
                assert sorted(panel._converted) == list(range(1, 9))
                if variant != "original":
                    assert len({c.analysis_sample.info.pv for c in candidates}) == (8 if variant == "distinct" else 1)
                    assert all(len(row.moves) == 256 for row in panel._converted.values())
                assert "変換中" not in panel.table.item(0, 4).text()
                assert panel.table.item(0, 4).toolTip()
                if index < 4:
                    panel.start_button.click()
        finally:
            timer.stop()
        report = dict(searches=5, rows=trace.counts["info"] - start_info, elapsed_seconds=perf_counter() - started,
                      gui=process_memory(os.getpid()), tick=distribution(histogram))
        # The 256 KiB line is discarded before delivery, the 16 KiB info
        # overflow reaches the parser and is absent from the accepted model.
        assert report["rows"] == 5 * 8026
        elapsed[mode] = report
        emit("flood_result", mode=mode, **report)
        panel.close_button.click()
        wait(lambda: window._analysis is None and not ctrl.busy, "end flood")


def failure_and_close(window, path, executable, trace):
    live = window.controller
    live.new_game_from_settings({"black_player": "Human", "white_player": "Human", "time_mode": "main_time",
                                 "main_time_min": 5, "show_game_result": False})
    assert live.submit_human_move(Move(None, "1f", drop_piece="N"))
    live.interrupt_match()
    open_record(window, path, 16)
    original = baseline_of(window)
    ctrl, panel = window.analysis_controller, window.analysis_panel
    study = enter(window, AnalysisEngine(str(executable)), INFINITE)
    wait(lambda: ctrl.state is AnalysisState.SEARCHING and panel.table.rowCount() > 0, "live engine before crash")
    pid = ctrl.pid
    assert trace.active == {pid: False} and same_process(pid, trace.processes[pid]) is not None
    stopped_at = perf_counter()
    os.kill(pid, signal.SIGTERM)
    wait(lambda: ctrl.state is AnalysisState.FAILED and not ctrl.busy, "reap terminated analysis engine")
    crash_reap_ms = (perf_counter() - stopped_at) * 1000
    assert ctrl.error and not ctrl.auto_search
    assert trace.active == {pid: False} and same_process(pid, trace.processes[pid]) is None
    del trace.active[pid]  # The independent OS check has verified the intended interrupted search.
    previous_go = trace.counts["go"]
    window._seek_analysis("元棋譜", 13)
    run_events_for(300)
    assert trace.counts["go"] == previous_go and study.result() is None
    panel.start_button.click()
    wait(lambda: panel.table.rowCount() > 0 and ctrl.state is AnalysisState.SEARCHING, "manual start after crash")
    assert ctrl.pid != pid and trace.counts["go"] == previous_go + 1
    assert study.result().update.snapshot.context.analysis_position_id == study.session.current.identity
    assert baseline_of(window) == original
    requested = perf_counter()
    window.close()
    wait(lambda: not window.isVisible() and not ctrl.busy and not panel.busy, "close during actual infinite search")
    assert not any(timer.isActive() for timer in (ctrl._debounce, window._search_timer,
                                                  window.clock_timer, window._close_retry))
    return dict(crashed_pid=pid, crash_reap_ms=round(crash_reap_ms, 2),
                close_reap_ms=round((perf_counter() - requested) * 1000, 2))


def run(args):
    set_affinity(args.affinity)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    from PySide6.QtGui import QFont, QFontDatabase
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    font = Path(os.environ["WINDIR"]) / "Fonts/meiryo.ttc"
    if QFontDatabase.addApplicationFont(str(font)) >= 0:
        app.setFont(QFont("Meiryo UI", 9))

    started = perf_counter()
    with args.out.open("w", encoding="utf-8") as log, TemporaryDirectory(prefix="roku-stress-") as temp:
        def emit(event, **data):
            print(json.dumps(dict(event=event, seconds=perf_counter() - started, **data), ensure_ascii=False),
                  file=log, flush=True)

        root = Path(temp)
        paths = create_inputs(root)
        trace = ProtocolTrace(emit)
        with observed_workers(trace):
            window = MainWindow(kifu_settings=QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat))
            window.resize(1100, 780)
            window.show()
            try:
                if args.case == "flood":
                    result = flood(window, paths[0], trace, emit, getattr(args, "variant", "original"))
                elif args.case == "failure":
                    result = failure_and_close(window, paths[0], args.nnue, trace)
                else:
                    result = cycles(window, paths, args.material, root, trace, emit, args.cycles, args.case == "material")
            finally:
                window.close()
                ctrl = window.analysis_controller
                wait(lambda: not window.isVisible() and not ctrl.busy and not window.analysis_panel.busy,
                     "reap on app exit")
                destroy_widgets(window, window.debug_window)
                run_events_for(20)
        trace.check()
        survivors = [pid for pid, creation in trace.processes.items() if same_process(pid, creation) is not None]
        assert not trace.active and not survivors
        emit("summary", unique_pids=len(trace.processes), survivors=survivors, protocol=trace.counts, **result)


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("case", choices=("mock", "material", "flood", "failure"))
    cli.add_argument("out", type=Path)
    cli.add_argument("--material", type=lambda value: Path(value).resolve())
    cli.add_argument("--nnue", type=lambda value: Path(value).resolve())
    cli.add_argument("--cycles", type=int, default=120)
    cli.add_argument("--affinity", type=lambda value: int(value, 0), default=None)
    run(cli.parse_args())
