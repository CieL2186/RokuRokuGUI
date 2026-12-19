"""Verify record-analysis regression IDs, Qt matrix, and paired match timings."""

from argparse import ArgumentParser
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from zipfile import ZipFile

import analysis_regression as existing
from analysis_soak import set_affinity


ROOT = Path(__file__).resolve().parents[2]
BASE = "513b214dc66b94a924312f4d3b87aeeccc9edef4"
CLOSE_MODULE = "test_main_window_close_gui"
CLOSE_TEST_COUNT = 10
PREVIOUS_GUI_MODULES = (*existing.MATRIX_TESTS, "test_record_analysis_gui")
GUI_MODULES = (*PREVIOUS_GUI_MODULES, CLOSE_MODULE, "test_game_result_dialog", "test_pause_resume_gui")
RELATED_CLOSE_TESTS = (
    "test_analysis_gui.AnalysisGuiTest.test_failure_can_leave_and_closing_app_reaps_active_analysis",
    "test_autosave.AutosaveTest.test_exit_back_then_wait_saves_the_current_interruption",
    "test_debug_log_stage4_gui.DebugLogCombinedGuiTest.test_main_close_cancels_inflight_export_while_leaving_existing_file",
    "test_engine_pause_resume.EnginePauseIntegrationTest.test_window_settings_cancel_keeps_pause_and_window_close_reaps_resident_engine",
    "test_game_result_dialog.GameResultGuiTest.test_exit_during_pending_ai_move_reaps_timer_and_engine_without_popup",
    "test_record_analysis_gui.RecordAnalysisGuiTest.test_close_window_reaps_running_battle_analysis_and_closes_enlarged_graph",
    "test_replay_gui.ReplayGuiTest.test_close_during_preparation_cancels_and_reaps_without_game_over",
)
CLOSE_PROBE = r"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from traceback import extract_stack
from unittest.mock import patch
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from qt_test_support import destroy_widgets, run_events_for
from source.gui.main_window import MainWindow

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
with TemporaryDirectory() as out:
    window = MainWindow(kifu_settings=QSettings(str(Path(out) / 'settings.ini'), QSettings.Format.IniFormat))
    window.show()
    run_events_for(25)
    timer = window._match_action_refresh
    starts = []
    start = timer.start
    def observed_start(*arguments):
        starts.append([frame.name for frame in extract_stack(limit=16)])
        return start(*arguments)
    with patch.object(timer, 'start', side_effect=observed_start):
        closed = window.close()
        immediate = timer.isActive()
        run_events_for(30)
        deferred = timer.isActive()
    print(json.dumps(dict(closed=closed, timer_active_at_close=immediate, timer_active_after_30ms=deferred,
                          single_shot=timer.isSingleShot(), interval_ms=timer.interval(), starts=starts)))
    destroy_widgets(window, window.debug_window)
"""


def export_baseline(out):
    baseline = out / "baseline"
    archive = out / "baseline.zip"
    subprocess.run(["git", "archive", "--format=zip", f"--output={archive}", BASE], cwd=ROOT, check=True)
    with ZipFile(archive) as package:
        package.extractall(baseline)
    return baseline


def regression(args, previous_ids):
    baseline = existing.run_command(args, "baseline-ids", ["-c", existing.DISCOVER], args.baseline)
    current = existing.run_command(args, "current-ids", ["-c", existing.DISCOVER])
    base_ids, current_ids = [log.read_text(encoding="utf-8").splitlines() for log in (baseline, current)]
    assert len(base_ids) == len(set(base_ids)) == 722
    assert len(current_ids) == len(set(current_ids)) == 756 + CLOSE_TEST_COUNT
    assert set(base_ids) <= set(current_ids), sorted(set(base_ids) - set(current_ids))
    existing_ids = {test for test in current_ids if test.split(".")[0] != CLOSE_MODULE}
    assert len(existing_ids) == 756
    if previous_ids is not None:
        previous = previous_ids.read_text(encoding="utf-8-sig").splitlines()
        assert len(previous) == 756 and set(previous) == existing_ids
    summary = {"base": BASE, "baseline_ids": 722, "current_ids": len(current_ids), "missing_ids": [],
               "previous_ids_compared": previous_ids is not None}
    summary["full"] = existing.check_tests(existing.run_command(
        args, f"current-{len(current_ids)}", ["-c", existing.RUN_TESTS, "discover", "-s", "tests", "--buffer"], timeout=600,
    ), len(current_ids))
    assert sum(test.split(".")[0] in PREVIOUS_GUI_MODULES for test in current_ids) == 92
    count = sum(test.split(".")[0] in GUI_MODULES for test in current_ids)
    for theme in ("light", "dark"):
        for scale in ("1", "1.25", "1.5", "2"):
            label = f"matrix-{theme}-{scale}"
            log = existing.run_command(args, label, ["-c", existing.RUN_THEME_TESTS, *GUI_MODULES, "--buffer"],
                                       env_overrides={"QT_SCALE_FACTOR": scale, "ROKU_ANALYSIS_TEST_THEME": theme})
            summary[label] = existing.check_tests(log, count)
    return summary


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("regression", "benchmark", "close-probe", "repeat-close"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--engine", type=Path)
    parser.add_argument("--affinity", type=lambda text: int(text, 0))
    parser.add_argument("--previous-ids", type=Path)
    parser.add_argument("--rounds", type=int, default=20)
    opts = parser.parse_args()
    opts.out = opts.out.resolve()
    opts.out.mkdir(parents=True, exist_ok=True)
    set_affinity(opts.affinity)
    args = SimpleNamespace(out=opts.out)
    if opts.mode != "repeat-close":
        args.baseline = export_baseline(opts.out)
    if opts.mode == "regression":
        summary = regression(args, opts.previous_ids)
    elif opts.mode == "repeat-close":
        assert opts.rounds > 0
        summary = {f"round-{number:02d}": existing.check_tests(existing.run_command(
            args, f"round-{number:02d}", ["-c", existing.RUN_TESTS, CLOSE_MODULE, *RELATED_CLOSE_TESTS, "--buffer"],
        ), CLOSE_TEST_COUNT + len(RELATED_CLOSE_TESTS)) for number in range(1, opts.rounds + 1)}
    elif opts.mode == "benchmark":
        assert opts.engine is not None
        existing.BASE, existing.CURRENT = BASE, "record-analysis-working-tree"
        args.nnue = opts.engine.resolve()
        summary = existing.benchmark(args)
    else:
        summary = {}
        for name, tree in (("baseline", args.baseline), ("current", ROOT)):
            log = existing.run_command(args, f"close-probe-{name}", ["-c", CLOSE_PROBE], tree)
            summary[name] = next(json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
                                 if line.startswith("{"))
    (opts.out / f"{opts.mode}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
