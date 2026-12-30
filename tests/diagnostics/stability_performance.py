"""Extra timings for the stability workloads, outside the product code."""
from collections import defaultdict
from contextlib import ExitStack
import os
import sys
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from source.controller.record_analysis_controller import RecordAnalysisController
from source.engine.ai_worker import AIWorker
from source.engine.usi_transport import Kind, UsiTransport
from source.gui.analysis_panel import AnalysisPanel
from source.gui.record_analysis_graph import RecordAnalysisGraph
from source.gui.record_analysis_panel import RecordAnalysisPanel, RecordResultsModel
from source.kifu import record_analysis_file as archive
from stage4_runtime import process_memory
from stability_measure import dense, measure_pv
from stability_stats import stats
from stability_worker import write


def profile(task, out):
    kind = task["workload"]
    samples = defaultdict(list)
    pending = {}
    counts = defaultdict(int)
    with ExitStack() as scope:
        def track(owner, attribute, key):
            original = getattr(owner, attribute)

            def run(*args, **kwargs):
                start = perf_counter_ns()
                try:
                    return original(*args, **kwargs)
                finally:
                    samples[key].append((perf_counter_ns() - start) / 1e6)

            scope.enter_context(patch.object(owner, attribute, run))

        if kind == "dense":
            track(archive.json, "loads", "json")
            track(archive, "_record_key", "record_key")
            track(archive, "_payload_digest" if hasattr(archive, "_payload_digest") else "analysis_digest",
                  "digest")
            track(archive, "_decode_engine", "engine")
            track(archive, "_decode_row", "restore_row")
            track(RecordAnalysisController, "restore", "controller")
            track(RecordResultsModel, "set_analysis", "table_reset")
            track(RecordResultsModel, "data", "table_cell")
            track(RecordAnalysisPanel, "refresh", "refresh")
            track(RecordAnalysisGraph, "paintEvent", "paint")
            original_open = Path.open

            def read_file(path, *args, **kwargs):
                stream = original_open(path, *args, **kwargs)
                if path.name == "dense.analysis.json":
                    original = stream.read

                    def read(*args, **kwargs):
                        start = perf_counter_ns()
                        chunk = original(*args, **kwargs)
                        samples["read"].append((perf_counter_ns() - start) / 1e6)
                        return chunk

                    stream.read = read
                return stream

            scope.enter_context(patch.object(Path, "open", read_file))
            result = dense(task, out)
        else:
            track(UsiTransport, "_flush", "flush")
            track(UsiTransport, "_info", "info")
            track(AIWorker, "_deliver_result", "delivery")
            if kind == "flood":
                from source.debug_log import DebugLogBook
                from stability_match import match
                track(DebugLogBook, "drain", "log_drain")
                track(AIWorker, "_poll_transport", "poll")
                app = QApplication([])
                app.setQuitOnLastWindowClosed(False)
                result = match(out, "flood", sys.executable, mode="none", rounds=10)
                result["required"] = ["flood.json"]
            else:
                emit = UsiTransport._emit
                refresh = AnalysisPanel.refresh

                def observe(transport, event, at_ns=None, **kwargs):
                    if event is Kind.BESTMOVE:
                        pending[id(kwargs["update"].snapshot)] = at_ns
                    return emit(transport, event, at_ns, **kwargs)

                def render(panel, snapshot, *args, **kwargs):
                    refresh(panel, snapshot, *args, **kwargs)
                    if panel._batch_ready and id(panel._snapshot) in pending:
                        samples["final_display"].append((perf_counter_ns() - pending.pop(id(panel._snapshot))) / 1e6)
                    if panel._snapshot is not None:
                        counts["max_rows"] = max(counts["max_rows"], len(panel._converted))

                scope.enter_context(patch.object(UsiTransport, "_emit", observe))
                scope.enter_context(patch.object(AnalysisPanel, "refresh", render))
                result = measure_pv(kind, out)
                assert len(samples["final_display"]) == 10 and not pending
    write(out / "profile.json", samples)
    result["required"].append("profile.json")
    result["profile"] = {key: stats(values) for key, values in samples.items() if values}
    result["counts"] = dict(counts)
    result["memory"] = process_memory(os.getpid())
    return result
