"""Workload adapters for the stability runner. Every run has its own output and temp directories."""
from collections import defaultdict
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

from stability_stats import stats
from stability_worker import HERE, write


def engine_files(executable):
    source = Path(executable)
    files = [source, *source.parent.glob("*.dll")]
    for name in ("engine_options.txt", "engine_name.txt", "eval/nn.bin"):
        path = source.parent / name
        if path.is_file():
            files.append(path)
    return files


def copied_engine(executable, target):
    source = Path(executable)
    hashes = {}
    for path in engine_files(source):
        relative = path.relative_to(source.parent)
        copy = target / relative
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, copy)
        hashes[str(relative)] = hashlib.sha256(path.read_bytes()).hexdigest()
        assert hashlib.sha256(copy.read_bytes()).hexdigest() == hashes[str(relative)]
    return str(target / source.name), hashes


def measure_pv(kind, out):
    import analysis_stress
    from source.engine.engine_transport import AnalysisTransport
    from source.engine.ai_worker import AIWorker
    from source.gui.analysis_panel import AnalysisPanel
    from source.gui.pv_conversion import PVConversion
    from source.gui.board_widget import BoardWidget
    original = analysis_stress.distribution
    samples = defaultdict(list)

    def distribution(histogram):
        for key, count in histogram.items():
            samples["ticks"].extend([key / 10] * count)
        return original(histogram)

    with ExitStack() as stack:
        stack.enter_context(patch.object(analysis_stress, "distribution", distribution))
        for cls, key in ((AnalysisTransport, "poll"), (AIWorker, "_poll_transport"),
                         (PVConversion, "_convert"), (AnalysisPanel, "refresh"), (BoardWidget, "paintEvent")):
            func = getattr(cls, key)

            def timed(*args, fn=func, name=key, **kwargs):
                start = perf_counter_ns()
                result = fn(*args, **kwargs)
                samples[name].append((perf_counter_ns() - start) / 1e6)
                if name == "poll":
                    samples["batch"].append(len(result))
                return result

            stack.enter_context(patch.object(cls, key, timed))
        path = out / "flood.jsonl"
        analysis_stress.run(SimpleNamespace(affinity=None, case="flood", variant=kind, out=path))
    last = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert last["event"] == "summary" and not last["survivors"]
    assert last["protocol"]["info"] == 80260 and last["protocol"]["go"] == last["protocol"]["bestmove"] == 10
    write(out / "samples.json", samples)
    return dict(required=[path.name, "samples.json"], seconds=last["seconds"],
                metrics={k: stats(v) for k, v in samples.items() if v})


def dense(task, out):
    import record_analysis_load
    from record_analysis_stage5 import window_scope, open_file
    from source.kifu.record_analysis_file import load_record_analysis
    from PySide6.QtWidgets import QApplication
    from qt_test_support import run_events_for
    fixture = Path(task["dense"])
    archive = fixture / "dense.analysis.json"
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    readings, drawings = [], []

    def capture(event, **data):
        if event == "normal_load":
            readings.append(data)

    with patch.object(record_analysis_load, "emit", capture), window_scope(out / "settings.ini") as window:
        replay = open_file(window, fixture / "long.ki2")
        expected = load_record_analysis(archive, replay).positions
        assert replay.total_plies == 5000 and len(expected) == 4985
        record_analysis_load.measure_load_trials(window, archive, expected, "dense", 4)
        panel = window.record_analysis_panel
        panel.tabs.setCurrentIndex(0)
        for mode in (0, 1):
            panel.graph_mode.setCurrentIndex(mode)
            run_events_for(100)
            assert panel.graph.isVisible()
            for ply in (16, 100, 2000, 4000, 5000):
                window.seek_replay(ply)
                run_events_for(25)
                assert panel.graph.selected == panel.table.currentIndex().row() == ply
                start = perf_counter_ns()
                assert not panel.graph.grab().isNull()
                drawings.append(dict(mode=mode, ply=ply, ms=(perf_counter_ns() - start) / 1e6))
    assert len(readings) == 2 and all(len(tab["samples"]) == 4 for tab in readings)
    write(out / "dense.json", dict(loads=readings, drawings=drawings))
    metrics = {}
    for tab in readings:
        for key in ("load_ms", "worker_ms", "load_interval_ms"):
            metrics[tab["tab"] + "_" + key] = stats([row[key] for row in tab["samples"]])
    for mode in (0, 1):
        metrics[f"draw_{mode}"] = stats([row["ms"] for row in drawings if row["mode"] == mode])
    return dict(required=["dense.json"], metrics=metrics)


def archive(out):
    with TemporaryDirectory() as path:
        for phase in ("save", "resume"):
            with (out / (phase + ".log")).open("xb") as log:
                subprocess.run([sys.executable, "-B", str(HERE / "wdl_archive_restart.py"), phase, path],
                               stdout=log, stderr=subprocess.STDOUT, check=True)
    return dict(required=["save.log", "resume.log"])


def wdl(task, out):
    import wdl_endurance
    args = ["wdl_endurance", task["wdl"], str(out / "wdl"), "--seconds", str(task["seconds"]),
            "--min-games", str(task["games"]), "--conditions", *(["B"] if task["seconds"] else ["A", "B"])]
    with patch.object(sys, "argv", args):
        wdl_endurance.main()
    required = ["wdl/package.json"]
    summaries = {}
    for mode in args[args.index("--conditions") + 1:]:
        prefix = "wdl/" + mode + "/"
        required.extend(prefix + name for name in ("games.jsonl", "memory.jsonl", "summary.json",
                                                    "verified-autosave.ki2", "verified-manual.ki2"))
        summary = json.loads((out / prefix / "summary.json").read_text(encoding="utf-8"))
        assert summary["seconds"] >= task["seconds"]
        totals = summary["totals"]
        assert totals["games"] >= task["games"] and totals["games"] == totals["autosaves_verified"]
        assert totals["games"] == totals["search_metadata_verified"] and totals["games"] * 2 == totals["pids_reaped"]
        assert totals["accepted"] == totals["emitted"] and (totals["accepted"] > 0) == (mode == "B")
        assert not any(summary[k] for k in ("remaining_timers", "remaining_workers", "remaining_pids", "remaining_files"))
        summaries[mode] = summary
    return dict(required=required, conditions=summaries)


def measure(task, out):
    kind = task["kind"]
    if kind == "profile":
        from stability_performance import profile
        return profile(task, out)
    if kind in ("shared", "distinct"):
        return measure_pv(kind, out)
    if kind == "dense":
        return dense(task, out)
    if kind == "archive":
        return archive(out)
    if kind == "wdl":
        return wdl(task, out)
    with TemporaryDirectory() as temp:
        engine, hashes = (copied_engine(task["engine"], Path(temp) / "engine") if kind != "flood"
                          else (sys.executable, {}))
        if kind in ("match", "flood", "clock"):
            from stability_match import exercise
            result = exercise(task, out, engine)
        elif kind in ("memory", "research", "mixed"):
            from stability_cycles import cycles
            result = cycles(task, out, engine)
        elif kind == "gat":
            import record_analysis_checks
            material, material_hashes = copied_engine(task["material"], Path(temp) / "material")
            args = ["record_analysis_checks", "gat", "--out", str(out / "gat"), "--nnue", engine,
                    "--material", material, "--gat", task["gat"]]
            with patch.object(sys, "argv", args):
                record_analysis_checks.main()
            result = dict(required=["gat/gat-nnue.ini", "gat/gat-material.ini"], material=material_hashes)
        elif kind == "study":
            from analysis_soak import run
            options = SimpleNamespace(case="interactive", affinity=None, seconds=task["seconds"],
                                      allocations=False, engine=Path(engine))
            path = out / "study.jsonl"
            with path.open("x", encoding="utf-8") as log:
                run(options, log)
            summary = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
            assert summary["event"] == "summary" and not summary["survivors"] and not summary["relevant_threads"]
            assert summary["operations"]["manual_restart"] > 0
            result = dict(required=[path.name], summary=summary)
        else:
            raise ValueError(kind)
        result["engine_files"] = hashes
        return result
