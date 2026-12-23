"""Measure opening the same dense v1 archive through either checkout's GUI."""

import argparse
from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("name")
    parser.add_argument("kifu", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--with-wdl", action="store_true")
    args = parser.parse_args()
    source = args.source.resolve()
    sys.path[:0] = [str(source), str(source / "tests"), str(source / "tests" / "diagnostics")]

    from PySide6.QtWidgets import QApplication
    from qt_test_support import run_events_for
    import record_analysis_load
    from record_analysis_load import measure_load_trials
    from record_analysis_stage5 import open_file, window_scope
    from source.kifu.record_analysis_file import load_record_analysis

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    with TemporaryDirectory(prefix="roku-wdl-dense-json-") as folder:
        root = Path(folder)
        with window_scope(root / "settings.ini") as window:
            replay = open_file(window, args.kifu.resolve())
            path = args.archive.resolve()
            archive = load_record_analysis(path, replay)
            if args.with_wdl:
                from source.engine.search_info import SearchEngine
                from source.engine.usi_parser import WinDrawLoss
                from source.kifu.record_analysis import PositionWinRate, RecordAnalysis
                from source.kifu.record_analysis_file import RecordAnalysisArchive, save_record_analysis

                source = SearchEngine(1, archive.engine.identity, archive.engine.executable, "a" * 32)
                dense = RecordAnalysis(replay, archive.analysis.selection, archive.analysis.settings)
                for ply, row in archive.positions:
                    first, *other = row.candidates
                    rate = PositionWinRate(source, WinDrawLoss("v1", "synthetic-load", "match", 532, 28, 440),
                                           first.pv.split()[0], first.progress.depth)
                    dense.store_result(ply, replace(row, candidates=(replace(first, win_rate=rate), *other)))
                path = root / "dense-v2-wdl.analysis.json"
                engine = replace(archive.engine, wdl_enabled=True)
                save_record_analysis(path, RecordAnalysisArchive(dense, engine), None)
                archive = load_record_analysis(path, replay)
                window.record_analysis_panel.graph_mode.setCurrentIndex(1)
            expected = archive.positions
            assert len(expected) == 4985 and window._replay.total_plies + 1 == 5001
            # Collect enough idle and recovery intervals even when consecutive
            # loads leave Qt work queued. Use the same window for all checkouts.
            record_analysis_load.run_events_for = lambda ms: run_events_for(max(ms, 350))
            measure_load_trials(window, path, expected, args.name, args.trials)


if __name__ == "__main__":
    main()
