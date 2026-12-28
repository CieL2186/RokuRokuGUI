"""Exercise a 5,001-frame view, dense saved results, and USI info floods."""

from argparse import ArgumentParser
from collections import defaultdict
import cProfile
from dataclasses import replace
import os
from pathlib import Path
from statistics import median
import sys
from threading import Lock, current_thread
from time import monotonic, perf_counter
from unittest.mock import patch
from zipfile import ZipFile

from record_analysis_stage5 import ArchiveTrace, Monitor, ROOT, emit, files, open_file, window_scope
from record_analysis_checks import complete
from analysis_soak import observed_workers, precise_timer, set_affinity, wait
from stage4_runtime import process_memory

from PySide6.QtWidgets import QApplication
from qt_test_support import run_events_for
from source.controller.analysis_controller import AnalysisEngine
from source.engine import engine_transport, analysis_files
from source.engine.search_info import CentipawnScore
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.engine.usi_parser import ScoreBound, SearchProgress, USIParser
from source.gui import record_analysis_io
from source.gui.record_analysis_graph import RecordAnalysisGraph
from source.gui.record_analysis_panel import RecordAnalysisPanel
from source.kifu.analysis_session import replay_search_position
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from source.kifu.record_analysis import PositionAnalysis, PositionAnalysisStatus, PositionCandidate, RecordAnalysis
from source.kifu import record_analysis_file
from source.kifu.record_analysis_file import MAX_ARCHIVE_BYTES, RecordAnalysisFileError, load_record_analysis
from source.kifu.replay import ReplaySession
from test_analysis_session import HISTORY, history_replay
from test_record_analysis import between
from test_record_analysis_file import engine_profile


TOTAL = 5000
CYCLE = ("6e5d", "5a4b", "5d6e", "4b5a")


def metrics(window, trace, call):
    timings = {"graph_paint": [], "panel_refresh": []}
    paint, refresh = RecordAnalysisGraph.paintEvent, RecordAnalysisPanel.refresh

    def measure(callback, key):
        def run(*args, **kwargs):
            started = monotonic()
            try:
                return callback(*args, **kwargs)
            finally:
                timings[key].append((monotonic() - started) * 1000)
        return run

    monitor = Monitor(window, trace)
    monitor.sampling.setInterval(100)
    try:
        with patch.object(RecordAnalysisGraph, "paintEvent", measure(paint, "graph_paint")), \
                patch.object(RecordAnalysisPanel, "refresh", measure(refresh, "panel_refresh")):
            return call()
    finally:
        monitor.stop()
        emit("gui_calls", **timings)


def flood(window, replay, mode):
    panel = window.record_analysis_panel
    batch = window.record_analysis_controller
    trace = ArchiveTrace()
    fixture = ROOT / "tests/diagnostics/analysis_flood_engine.py"
    engine = AnalysisEngine(sys._base_executable, ("-u", str(fixture), mode))
    settings = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 1, 8)
    window.seek_replay(16)
    panel.tabs.setCurrentIndex(1)

    def run():
        assert batch.open(replay, engine, selection=between(16, 16), settings=settings)
        complete(batch, 120)
        result = batch.analysis.result(16)
        assert result.status is PositionAnalysisStatus.COMPLETE
        assert len(result.candidates) == 8 and len(result.candidates[0].pv.split()) == 256
        assert result.candidates[0].pv_truncated
        wait(lambda: "256" in panel.details.toPlainText() and not panel.busy, "long Japanese PV visible", 40)
        assert "第8候補" in panel.details.toPlainText()
        assert trace.counts["info"] >= 8000, trace.counts
        assert panel.graph.series.last_ply == TOTAL
        emit("flood_result", kind=mode, info=trace.counts["info"], candidates=len(result.candidates), pv_tokens=256,
             ply=16, score=result.score.value, gui_memory=process_memory(os.getpid()))

    emit("load_phase", phase="flood-" + mode)
    with observed_workers(trace):
        metrics(window, trace, run)
    trace.check()
    assert not trace.active and len(trace.processes) == 1
    batch.close()


def dense_results(window, replay, args):
    batch = window.record_analysis_controller
    panel = window.record_analysis_panel
    settings = AnalysisSearchSettings(AnalysisSearchMode.NODES, 30000, 8)
    analysis = RecordAnalysis(replay, between(16, TOTAL), settings)
    before = process_memory(os.getpid())
    started = monotonic()
    templates = []
    for offset in range(4):
        cycle = CYCLE[offset:] + CYCLE[:offset]
        position = replay_search_position(ReplaySession(replay, 16 + offset)).to_position()
        legal = sorted(move.to_usi() for move in position.iter_legal_moves() if move.to_usi() != cycle[0])
        assert len(legal) >= 7
        templates.append((cycle, legal[:7]))
    for ply in analysis.plies:
        cycle, alternatives = templates[ply % 4]
        score = CentipawnScore(ply % 1300 - 650, ScoreBound.EXACT)
        stats = SearchProgress(depth=23, seldepth=31, time_ms=342, nodes=30129, nps=88096)
        candidates = [PositionCandidate(1, score, stats, " ".join(cycle * 64), True)]
        candidates.extend(PositionCandidate(rank, CentipawnScore(score.value - rank, ScoreBound.EXACT),
                                            replace(stats, depth=22), item, False)
                          for rank, item in enumerate(alternatives, 2))
        analysis.store_result(ply, PositionAnalysis(
            PositionAnalysisStatus.COMPLETE, score, 23, USIParser.parse_bestmove(cycle[0]),
            tuple(candidates), progress=stats, score_pv_first=cycle[0],
        ))
    emit("dense_retention", rows=analysis.processed_count, total_frames=TOTAL + 1,
         candidates=analysis.processed_count * 8, long_pvs=analysis.processed_count,
         seconds=monotonic() - started, memory_before=before, memory_after=process_memory(os.getpid()))
    assert batch.restore(analysis, replace(engine_profile(), candidates=8))
    assert batch.analysis.processed_count == TOTAL - 15
    panel.tabs.setCurrentIndex(0)
    trace = ArchiveTrace()
    path = args.out / "dense.analysis.json"
    original = analysis.saved_results()
    plys = (0, 11, 12, 13, 16, 100, 2000, TOTAL)
    reference = {ply: panel.graph.series.point_at(ply) for ply in plys}

    def navigation():
        for select in plys:
            window.seek_replay(select)
            run_events_for(25)
            assert panel.graph.selected == select and panel.table.currentIndex().row() == select
        assert not panel.graph.grab().isNull()
    def restore_and_compare():
        assert batch.analysis.saved_results() == original
        assert all(panel.graph.series.point_at(ply) == reference[ply] for ply in plys)
        window.seek_replay(16)
        panel.tabs.setCurrentIndex(1)
        wait(lambda: "256" in panel.details.toPlainText() and not panel.busy, "restored dense Japanese PV", 30)

    for phase, work in (("dense-navigation", navigation), ("dense-save", lambda: files(window, path, True)),
                        ("dense-load", lambda: files(window, path, False)), ("dense-pv", restore_and_compare)):
        emit("load_phase", phase=phase)
        metrics(window, trace, work)
    oversize = args.out / "oversize.json"
    with oversize.open("wb") as stream:
        stream.truncate(MAX_ARCHIVE_BYTES + 1)
    try:
        load_record_analysis(oversize, replay)
    except RecordAnalysisFileError as exc:
        assert "大きすぎ" in str(exc), exc
    else:
        raise AssertionError("archive beyond real size limit was accepted")
    finally:
        oversize.unlink()
    emit("dense_ok", bytes=path.stat().st_size, retained_rows=len(original), real_oversize_bytes=MAX_ARCHIVE_BYTES + 1)


def load(args):
    kifu = args.out / "long.ki2"
    moves = (*HISTORY[:16], *(CYCLE * ((TOTAL - 16) // 4)))
    prepared = history_replay(history=moves, games_plies=TOTAL).prepared
    save_ki2(Ki2SavePlan(prepared.source, kifu, Ki2OutputFormat.ENRICHED))
    with window_scope(args.out / "load.ini") as window:
        start = monotonic()
        replay = open_file(window, kifu)
        assert replay.total_plies == TOTAL
        emit("long_open", frames=TOTAL + 1, seconds=monotonic() - start, memory=process_memory(os.getpid()))
        for mode in ("complete", "mixed"):
            flood(window, replay, mode)
        dense_results(window, replay, args)
    assert not list(args.out.glob(".roku-analysis-*.tmp"))
    emit("load_cleanup", memory=process_memory(os.getpid()))


def fingerprint(args):
    kifu = args.out / "fingerprint.ki2"
    save_ki2(Ki2SavePlan(history_replay(games_plies=16).prepared.source, kifu, Ki2OutputFormat.ENRICHED))
    counts = []
    lock = Lock()
    original = analysis_files.file_sha256

    def measured(path, cancelled):
        before = process_memory(os.getpid())
        started = monotonic()
        result = original(path, cancelled)
        row = {"name": path.name, "bytes": path.stat().st_size, "seconds": monotonic() - started,
               "memory_before": before, "memory_after": process_memory(os.getpid())}
        with lock:
            counts.append(row)
        return result

    with patch.object(analysis_files, "file_sha256", measured), patch.object(engine_transport, "file_sha256", measured), \
            window_scope(args.out / "fingerprint.ini") as window:
        replay = open_file(window, kifu)
        batch = window.record_analysis_controller
        start = monotonic()
        assert batch.open(replay, AnalysisEngine(str(args.engine)), selection=between(12, 12),
                          settings=AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 1))
        complete(batch, 30)
        assert batch.archive_engine.verifiable
        emit("fingerprint", seconds_to_complete=monotonic() - start, calls=counts)
        assert [row["name"] for row in counts].count("nn.bin") == 2


def profile_load(args):
    fixture = args.fixture.resolve()
    archive = fixture / "dense.analysis.json"
    with window_scope(args.out / "profile.ini") as window:
        open_file(window, fixture / "long.ki2")
        panel = window.record_analysis_panel
        times = defaultdict(lambda: [0, 0.0])

        def measured(callback, stage):
            def wrapped(*args, **kwargs):
                started = perf_counter()
                try:
                    return callback(*args, **kwargs)
                finally:
                    times[stage][0] += 1
                    times[stage][1] += perf_counter() - started
            return wrapped

        for mode, tab in (("results", 1), ("graph", 0), ("results-repeat", 1)):
            panel.tabs.setCurrentIndex(tab)
            times.clear()
            emit("load_phase", phase="profile-" + mode)
            with patch.object(record_analysis_file.json, "loads", measured(record_analysis_file.json.loads, "json.loads")), \
                    patch.object(record_analysis_file, "analysis_digest", measured(record_analysis_file.analysis_digest, "digest")), \
                    patch.object(record_analysis_file, "_decode_row", measured(record_analysis_file._decode_row, "rows")):
                metrics(window, ArchiveTrace(), lambda: (files(window, archive, False), run_events_for(150)))
            emit("profile_load", tab=mode, parts=dict(times))

        panel.tabs.setCurrentIndex(0)
        profile = cProfile.Profile()
        started = perf_counter()
        profile.enable()
        assert not panel.graph.grab().isNull()
        profile.disable()
        report = []
        for entry in profile.getstats():
            function = getattr(entry.code, "co_name", str(entry.code))
            module = Path(getattr(entry.code, "co_filename", "Qt")).name
            if function in ("paintEvent", "_draw_numeric", "_plot_point", "position_text", "result"):
                report.append({"module": module, "function": function, "calls": entry.callcount,
                               "seconds": entry.totaltime})
        emit("profile_paint", seconds=perf_counter() - started, frames=panel.graph.series.last_ply + 1, calls=report)


def measure_load_trials(window, archive, expected, dataset, trials):
    ticks = []
    worker_times = []
    original = record_analysis_io.load_record_analysis
    timer = precise_timer(25, lambda: ticks.append(perf_counter()))

    def measured(*args, **kwargs):
        assert current_thread().name.startswith("record-analysis-io")
        started = perf_counter()
        result = original(*args, **kwargs)
        worker_times.append(1000 * (perf_counter() - started))
        return result

    with patch.object(record_analysis_io, "load_record_analysis", measured):
        for tab, index in (("graph", 0), ("results", 1)):
            window.record_analysis_panel.tabs.setCurrentIndex(index)
            results = []
            for _ in range(trials):
                ticks.clear()
                worker_times.clear()
                timer.start()
                try:
                    run_events_for(100)
                    started = perf_counter()
                    files(window, archive, False)
                    loaded = perf_counter()
                    run_events_for(100)
                finally:
                    timer.stop()
                spans = list(zip(ticks, ticks[1:]))
                baseline = [1000 * (b - a) for a, b in spans if b <= started]
                during = [1000 * (b - a) for a, b in spans if a <= loaded and b >= started]
                after = [1000 * (b - a) for a, b in spans if a > loaded]
                assert len(worker_times) == 1 and baseline and during and after
                assert window.record_analysis_controller.analysis.saved_results() == expected
                results.append({"load_ms": 1000 * (loaded - started), "worker_ms": worker_times[0],
                                "idle_interval_ms": max(baseline), "load_interval_ms": max(during),
                                "after_load_interval_ms": max(after)})
            emit("normal_load", dataset=dataset, tab=tab, frames=window._replay.total_plies + 1,
                 rows=len(expected), bytes=archive.stat().st_size, samples=results,
                 medians_ms={key: median(item[key] for item in results) for key in results[0]},
                 maxima_ms={key: max(item[key] for item in results) for key in results[0]})


def normal_load(args):
    games = []
    with ZipFile(args.gat) as source:
        for entry in source.infolist():
            if not entry.is_dir() and entry.filename.casefold().endswith(".ki2"):
                path = args.out / f"gat-{len(games):02d}.ki2"
                path.write_bytes(source.read(entry))
                games.append((len(load_ki2(path).record.moves), path))
    assert len(games) == 17
    games.sort()
    for label, (_, path) in zip(("gat-small", "gat-median", "gat-large"), (games[0], games[8], games[-1])):
        archive = path.with_suffix(".analysis.json")
        trace = ArchiveTrace()
        with observed_workers(trace), window_scope(args.out / f"{label}.ini") as window:
            replay = open_file(window, path)
            batch = window.record_analysis_controller
            settings = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 4, 3)
            assert batch.open(replay, AnalysisEngine(str(args.engine)), settings=settings)
            complete(batch, 30)
            expected = batch.analysis.saved_results()
            assert len(expected) == replay.total_plies + 1
            files(window, archive, True)
            measure_load_trials(window, archive, expected, label, args.trials)
        trace.check_closed()
    with window_scope(args.out / "soak-fixture.ini") as window:
        replay = open_file(window, args.fixture / "soak.ki2")
        archive = args.fixture / "soak.complete.analysis.json"
        expected = load_record_analysis(archive, replay).positions
        assert len(expected) == 250
        measure_load_trials(window, archive, expected, "soak-250", args.trials)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("load", "fingerprint", "profile-load", "normal-load"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--engine", type=lambda path: Path(path).resolve())
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--gat", type=Path)
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--affinity", type=lambda mask: int(mask, 0))
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    set_affinity(args.affinity)
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    {"load": load, "fingerprint": fingerprint, "profile-load": profile_load, "normal-load": normal_load}[args.mode](args)


if __name__ == "__main__":
    main()
