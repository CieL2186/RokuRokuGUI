"""Verify saved analysis, real engines, GUI ownership, and stress inputs."""

from argparse import ArgumentParser
from collections import Counter
import gc
from itertools import product
import os
from pathlib import Path
import shutil
import sys
from threading import enumerate as threads
from time import monotonic
from unittest.mock import patch
from zipfile import ZipFile

from record_analysis_stage5 import (
    ArchiveTrace, TimerResidualError, check_rows, emit, files, open_file, timings_for, verify_commands, window_scope,
)
from analysis_positions import verify_gat
from analysis_soak import hash_file, observed_workers, set_affinity, wait
from stage4_runtime import process_memory, same_process

from PySide6.QtCore import QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from source.controller.analysis_controller import AnalysisEngine, AnalysisState
from source.controller.record_analysis_controller import RecordAnalysisState
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from source.kifu.record_analysis import PositionAnalysisStatus
from source.kifu.record_analysis_file import load_record_analysis
from test_analysis_controller import FIXTURE, MULTIPV
from test_analysis_session import history_replay
from test_record_analysis import between


def complete(batch, seconds=25):
    wait(lambda: batch.state in (RecordAnalysisState.COMPLETE, RecordAnalysisState.FAILED) and not batch.busy,
         ("analysis completion", batch.state, batch.error), seconds)
    assert batch.state is RecordAnalysisState.COMPLETE, batch.error


def mock_engine(out, mode="normal", logfile="mock.log"):
    return AnalysisEngine(sys._base_executable, ("-u", str(FIXTURE), str(out / logfile), str(out / "gate"), mode, MULTIPV))


def view_ply(window, ply):
    panel = window.record_analysis_panel
    view = window._replay
    assert view.ply == ply and panel.graph.selected == ply == panel.table.currentIndex().row(), ply
    assert window.board_widget._board == view.frame.board_for_display()
    assert window.board_widget.last_move == view.last_move


def choose_graph(window, ply):
    graph = window.record_analysis_panel.graph
    axis = graph._axis()
    point = QPointF(graph._x(axis, ply), axis.center().y()).toPoint()
    QTest.mouseClick(graph, Qt.MouseButton.LeftButton, pos=point)
    view_ply(window, ply)


def short_engines(args):
    kifu = args.out / "placement-and-battle.ki2"
    save_ki2(Ki2SavePlan(history_replay(games_plies=16).prepared.source, kifu, Ki2OutputFormat.ENRICHED))
    conditions = ((AnalysisSearchMode.MOVETIME, 200), (AnalysisSearchMode.DEPTH, 4),
                  (AnalysisSearchMode.NODES, 30000))
    for name, path in (("nnue", args.nnue), ("material", args.material)):
        for (mode, value), rank in product(conditions, (1, 3, 8)):
            settings = AnalysisSearchSettings(mode, value, rank)
            trace = ArchiveTrace()
            with observed_workers(trace), window_scope(args.out / "short.ini") as window:
                replay = open_file(window, kifu)
                batch = window.record_analysis_controller
                started = monotonic()
                assert batch.open(replay, AnalysisEngine(str(path)), settings=settings)
                complete(batch, 30)
                stats = check_rows(batch.analysis)
                assert batch.engine_profile[1] == rank, batch.engine_profile
                assert stats["rows"] == 17 and not stats["status"].get("failed"), stats
                assert rank in stats["candidate_count_distribution"], stats
                assert any(batch.analysis.result(ply).candidates for ply in range(12))
                assert any(batch.analysis.result(ply).candidates for ply in range(12, 17))
                verify_commands(trace, replay, 0, replay.total_plies, settings)
                for ply in (0, 11, 12, 13, replay.total_plies):
                    choose_graph(window, ply)
                panel = window.record_analysis_panel
                point = panel.graph.series.point_at(13)
                for axis in (1, 2, 0):
                    panel.axis.setCurrentIndex(axis)
                    assert panel.graph.series.point_at(13) == point
                panel.expand_button.click()
                assert panel._expanded_graph.series.point_at(13) == point
                panel._expanded.close()
                emit("engine_mode", engine=name, mode=mode.value, limit=value, expected_multipv=rank,
                     seconds=monotonic() - started, verifiable=batch.archive_engine.verifiable, **stats)
            trace.check_closed()


def gat(args):
    errors = []
    for name, executable in (("nnue", args.nnue), ("material", args.material)):
        try:
            gat_engine(args, name, executable)
        except TimerResidualError as exc:
            errors.append((name, exc.args[0]))
            emit("gat_close_fault", engine=name, timers=exc.args[0])
    assert not errors, errors


def close_nnue(args):
    kifu = args.out / "close.ki2"
    save_ki2(Ki2SavePlan(history_replay(games_plies=16).prepared.source, kifu, Ki2OutputFormat.ENRICHED))
    original = hash_file(kifu)
    engine = AnalysisEngine(str(args.nnue))
    for mode in ("running", "paused", "complete"):
        trace = ArchiveTrace()
        archive = args.out / f"{mode}.analysis.json"
        before = set(threads())
        with observed_workers(trace), window_scope(args.out / f"{mode}.ini") as window:
            replay = open_file(window, kifu)
            batch = window.record_analysis_controller
            panel = window.record_analysis_panel
            if mode == "complete":
                settings = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 4, 3)
            else:
                settings = AnalysisSearchSettings(AnalysisSearchMode.MOVETIME, 1500, 3)
            assert batch.open(replay, engine, selection=between(11, 13), settings=settings)
            if mode == "running":
                wait(lambda: trace.counts["go"] == 1, "first search", 10)
                assert batch.state is RecordAnalysisState.RUNNING and batch._search.pid in trace.active
            elif mode == "paused":
                wait(lambda: trace.counts["go"] == 2, "second search", 10)
                panel.stop_button.click()
                wait(lambda: batch.state is RecordAnalysisState.PAUSED, "paused", 10)
                assert batch.analysis.processed_count == 1
                assert batch._search.pid is not None and not trace.active
                files(window, archive, True)
            else:
                complete(batch)
                assert batch.analysis.processed_count == 3 and batch._search.pid is None
                files(window, archive, True)
            saved = batch.analysis.saved_results()
            timer = window._match_action_refresh
            all_timers = {**timings_for(window), "record_pv": panel._pv_timer}
            with patch.object(timer, "start", wraps=timer.start) as reserve:
                started = monotonic()
                window.close()
                assert not timer.isActive()
                wait(lambda: not window.isVisible() and not batch.busy, "close and reap actual NNUE", 15)
                seconds = monotonic() - started
                reserve.assert_not_called()
            assert not [name for name, item in all_timers.items() if item.isActive()]
            assert not (panel.busy or window._record_io.busy)
        trace.check_closed()
        assert len(trace.processes) == 1 and trace.counts["quit"] == 1
        assert trace.counts["stop"] == (0 if mode == "complete" else 1)
        assert trace.counts["go"] == trace.counts["bestmove"] == {"running": 1, "paused": 2, "complete": 3}[mode]
        if mode != "running":
            assert load_record_analysis(archive, replay).positions == saved
        assert hash_file(kifu) == original
        wait(lambda: not [t for t in threads() if t not in before and t.name.startswith(("ki2-", "record-analysis", "pv-"))],
             "worker exit", 10)
        assert not list(args.out.rglob("*.tmp"))
        emit("nnue_close", mode=mode, seconds=seconds, pid=next(iter(trace.processes)), settled=len(saved),
             commands=dict(trace.counts), timer_reservations=0, processes_left=0, temporaries_left=0)


def gat_engine(args, name, executable):
    verify_gat(args.gat, executable)
    counts = Counter()
    started = monotonic()
    with window_scope(args.out / f"gat-{name}.ini") as window, ZipFile(args.gat) as source:
        for entry in source.infolist():
            if entry.is_dir() or not entry.filename.casefold().endswith(".ki2"):
                continue
            data = source.read(entry)
            file = args.out / f"gat-{counts['games']:02d}.ki2"
            file.write_bytes(data)
            replay = open_file(window, file)
            assert replay.placement_plies is None
            batch = window.record_analysis_controller
            settings = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 1, 1)
            trace = ArchiveTrace()
            with observed_workers(trace):
                assert batch.open(replay, AnalysisEngine(str(executable)), settings=settings)
                complete(batch, 30)
            trace.check_closed()
            verify_commands(trace, replay, 0, replay.total_plies, settings)
            result = check_rows(batch.analysis)
            assert result["rows"] == replay.total_plies + 1
            counts["games"] += 1
            counts["moves"] += replay.total_plies
            counts["positions"] += result["rows"]
            counts.update(result["status"])
            counts["searched"] += trace.counts["go"]
            assert file.read_bytes() == data
            window.leave_replay()
            wait(lambda: batch.state is RecordAnalysisState.IDLE, "leave GAT replay")
            file.unlink()
        assert (counts["games"], counts["moves"], counts["positions"], counts["unavailable"], counts["searched"]) == (
            17, 741, 758, 15, 743,
        ), counts
        assert not counts["failed"]
        emit("gat_batch", engine=name, archive_sha256=hash_file(args.gat), seconds=monotonic() - started, **counts)


def repeat(args):
    kifu = args.out / "shared.ki2"
    save_ki2(Ki2SavePlan(history_replay(games_plies=16).prepared.source, kifu, Ki2OutputFormat.ENRICHED))
    original = hash_file(kifu)
    started = monotonic()
    totals = Counter()
    for cycle in range(1, args.cycles + 1):
        out = args.out / f"cycle-{cycle:03d}"
        out.mkdir()
        engine = mock_engine(out, "record_stop_at_boundary")
        trace = ArchiveTrace()
        archive = out / "analysis.json"
        settings = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 2, 3)
        with observed_workers(trace), window_scope(out / "settings.ini") as window:
            replay = open_file(window, kifu)
            batch = window.record_analysis_controller
            panel = window.record_analysis_panel
            assert batch.open(replay, engine, selection=between(11, 14), settings=settings)
            wait(lambda: trace.counts["go"] >= 2, "search paused at the boundary")
            panel.stop_button.click()
            wait(lambda: batch.state is RecordAnalysisState.PAUSED, "stop acknowledgement")
            prior = batch.analysis.saved_results()
            assert [ply for ply, _ in prior] == [11], prior
            files(window, archive, True)
            files(window, archive, False)
            stored = batch.analysis
            assert not batch.busy and batch.current_ply == 12 and stored.saved_results() == prior
            for ply in (0, 11, 12, 13, replay.total_plies, 13):
                choose_graph(window, ply)
            with patch.object(window, "_choose_analysis_settings",
                              return_value=(mock_engine(out, logfile="study.log"), settings)):
                panel.study_button.click()
            wait(lambda: window.analysis_controller.state is AnalysisState.COMPLETE, "AI study entered")
            assert window._analysis.session.record_ply == 13
            window.analysis_navigation.first_button.click()
            window.analysis_panel.close_button.click()
            wait(lambda: window._analysis is None and panel.isVisible(), "return from AI study")
            view_ply(window, 13)
            assert batch.analysis is stored and stored.saved_results() == prior and batch.state is RecordAnalysisState.PAUSED
            (out / "gate").touch()
            with patch.object(window, "_choose_record_resume_engine", return_value=engine):
                panel.resume_button.click()
            complete(batch)
            rows = batch.analysis.saved_results()
            assert tuple(ply for ply, _ in rows) == (11, 12, 13, 14) and rows[0] == prior[0]
            positions = [line for line in (out / "mock.log").read_text(encoding="utf-8").splitlines()
                         if line.startswith("position ")]
            assert [len(line.partition(" moves ")[2].split()) for line in positions] == [11, 12, 12, 13, 14]
            files(window, archive, True)
            files(window, archive, False)
            assert batch.analysis.saved_results() == load_record_analysis(archive, replay).positions == rows
            assert all(result.status is PositionAnalysisStatus.COMPLETE for _, result in rows)
            assert hash_file(kifu) == original
            totals.update({"start": 1, "stop": 1, "resume": 1, "save": 2, "load": 2, "study_roundtrip": 1})
        trace.check_closed()
        totals["close"] += 1
        totals["engine_processes"] += len(trace.processes)
        assert not list(out.glob(".roku-analysis-*.tmp"))
        if cycle == 1 or cycle % 10 == 0:
            gc.collect()
            emit("repeat_progress", cycle=cycle, memory=process_memory(os.getpid()), **totals)
    assert totals["close"] == args.cycles
    assert totals["engine_processes"] == 3 * args.cycles
    emit("repeat_summary", cycles=args.cycles, seconds=monotonic()-started, engine_residue=0,
         temporary_residue=0, **totals)


def integrity_faults(args):
    engine_dir = args.out / "asset-check-engine"
    (engine_dir / "eval").mkdir(parents=True)
    for source in (args.nnue, *args.nnue.parent.glob("*.dll")):
        shutil.copy2(source, engine_dir / source.name)
    evaluation = engine_dir / "eval/nn.bin"
    shutil.copy2(args.nnue.parent / "eval/nn.bin", evaluation)
    engine = AnalysisEngine(str(engine_dir / args.nnue.name))
    kifu = args.out / "faults.ki2"
    save_ki2(Ki2SavePlan(history_replay(games_plies=16).prepared.source, kifu, Ki2OutputFormat.ENRICHED))
    trace = ArchiveTrace()
    with observed_workers(trace), window_scope(args.out / "faults.ini") as window:
        replay = open_file(window, kifu)
        batch = window.record_analysis_controller
        panel = window.record_analysis_panel
        settings = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 2)

        def checkpoint():
            if batch.state is RecordAnalysisState.RUNNING and batch.analysis.processed_count == 1:
                batch.stop(release_engine=True)

        batch.changed.connect(checkpoint)
        assert batch.open(replay, engine, selection=between(11, 14), settings=settings)
        wait(lambda: batch.state is RecordAnalysisState.PAUSED and not batch.busy, "initial checkpoint")
        batch.changed.disconnect(checkpoint)
        prior = batch.analysis.saved_results()
        archive = args.out / "faults.analysis.json"
        files(window, archive, True)
        files(window, archive, False)
        assert trace.counts["go"] == 1

        def resume():
            with patch.object(window, "_choose_record_resume_engine", return_value=engine):
                panel.resume_button.click()

        override = engine_dir / "engine_options.txt"
        override.write_text("option name Threads type spin default 2 min 1 max 512\n", encoding="ascii")
        resume()
        wait(lambda: batch.state is RecordAnalysisState.FAILED and not batch.busy, "USI settings rejection")
        assert "USI設定" in batch.error and trace.counts["go"] == 1, (batch.error, trace.counts)
        assert batch.analysis.saved_results() == prior
        emit("resume_rejected", case="engine_options", message=batch.error)
        override.unlink()
        with evaluation.open("r+b") as stream:
            original = stream.read(1)
            stream.seek(0)
            stream.write(bytes((original[0] ^ 1,)))
        resume()
        wait(lambda: batch.state is RecordAnalysisState.FAILED and not batch.busy, "evaluation rejection")
        assert "評価ファイル" in batch.error and trace.counts["go"] == 1
        assert batch.analysis.saved_results() == prior
        emit("resume_rejected", case="evaluation_bytes", message=batch.error)
        shutil.copyfile(args.nnue.parent / "eval/nn.bin", evaluation)
        resume()
        complete(batch)
        assert batch.analysis.processed_count == 4 and batch.analysis.saved_results()[0] == prior[0]
    trace.check_closed()


def stop_timeout(args):
    path = args.out / "timeout.ki2"
    save_ki2(Ki2SavePlan(history_replay(games_plies=16).prepared.source, path, Ki2OutputFormat.ENRICHED))
    fixture = Path(__file__).with_name("record_analysis_timeout_engine.py")
    probe = args.out / "timeout-usi.log"
    engine = AnalysisEngine(sys._base_executable, ("-u", str(fixture), str(probe)))
    trace = ArchiveTrace()
    with observed_workers(trace), window_scope(args.out / "timeout.ini") as window:
        replay = open_file(window, path)
        batch = window.record_analysis_controller
        panel = window.record_analysis_panel
        assert batch.open(replay, engine, selection=between(11, 13))
        wait(lambda: trace.counts["go"] == 2, "hung second search")
        assert batch.analysis.processed_count == 1
        started = monotonic()
        panel.stop_button.click()
        wait(lambda: batch.state is RecordAnalysisState.FAILED and not batch.busy, "stop deadline and kill", 8)
        elapsed = monotonic() - started
        assert "応答期限切れ" in batch.error, batch.error
        assert trace.counts["go"] == 2 and trace.counts["bestmove"] == 1 and trace.counts["stop"] == 1
        assert batch.analysis.processed_count == 1 and batch.current_ply == 12
        assert batch.analysis.result(12).status is PositionAnalysisStatus.PENDING
        emit("stop_timeout", seconds=elapsed, error=batch.error, committed=batch.analysis.processed_count,
             trace_errors=trace.errors)
    # This fixture intentionally never sends bestmove after stop. Verify the expected protocol fault and reaping.
    assert trace.errors == ["quit preceded bestmove"], trace.errors
    assert not [pid for pid, creation in trace.processes.items() if same_process(pid, creation)]
    wait(lambda: not [t for t in threads() if t.name.startswith("record-analysis")], "workers after kill")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("short", "gat", "repeat", "integrity", "timeout", "close-nnue"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--nnue", type=lambda path: Path(path).resolve())
    parser.add_argument("--material", type=lambda path: Path(path).resolve())
    parser.add_argument("--gat", type=lambda path: Path(path).resolve())
    parser.add_argument("--cycles", type=int, default=120)
    parser.add_argument("--affinity", type=lambda mask: int(mask, 0))
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    set_affinity(args.affinity)
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    {"short": short_engines, "gat": gat, "repeat": repeat, "integrity": integrity_faults,
     "timeout": stop_timeout, "close-nnue": close_nnue}[args.mode](args)


if __name__ == "__main__":
    main()
