"""Isolated worker for stability.py. The parent owns the job and the final verdict."""
import faulthandler
import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
BASELINE = HERE / "baseline-872.txt"
QUICK = ("test_match_clock", "test_match_pause_resume", "test_usi_transport", "test_match_transport",
         "test_analysis_transport", "test_gui_design", "test_gui_style", "test_pv_display")
GUI = ("test_main_window_close_gui", "test_ai_move_pacing_gui", "test_match_transport", "test_analysis_transport",
       "test_gui_style", "test_match_settings_tabs", "test_match_time_settings", "test_game_result_dialog",
       "test_kifu_io_gui", "test_debug_log_stage4_gui", "test_search_settings_dialog",
       "test_experimental_wdl.ExperimentalWDLGuiTest", "test_gui_design", "test_board_display",
       "test_search_info_gui", "test_analysis_gui", "test_record_analysis_gui", "test_pause_resume_gui",
       "test_placement_replay_gui", "test_replay_gui", "test_move_list_widget")
ABNORMAL = ("test_usi_transport", "test_match_transport", "test_analysis_transport",
            "test_engine_communication", "test_engine_pause_resume", "test_main_window_close_gui")


def write(path, data):
    with path.open("x", encoding="utf-8") as output:
        json.dump(data, output, ensure_ascii=False, indent=2)


def ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from ids(test)
        else:
            yield test.id()


def validate_ids(discovered, full):
    if not discovered or len(discovered) != len(set(discovered)):
        raise ValueError("Empty suite or duplicate test ID")
    if full:
        baseline = BASELINE.read_text(encoding="utf-8").splitlines()
        if len(baseline) != 872 or len(set(baseline)) != 872:
            raise ValueError("Invalid baseline")
        missing = set(baseline).difference(discovered)
        if missing:
            raise ValueError(f"Missing test IDs: {sorted(missing)}")
        return len(set(discovered) - set(baseline))


def suite_for(task):
    loader = unittest.TestLoader()
    if task["kind"] == "full":
        return loader.discover(str(ROOT / "tests"), pattern="test*.py")
    if task["kind"] == "gui":
        from PySide6.QtGui import QFont, QFontDatabase
        from PySide6.QtWidgets import QApplication
        from test_analysis_gui import analysis_palette
        app = QApplication([])
        app.setStyle("Fusion")
        app.setPalette(analysis_palette(task["theme"] == "dark"))
        font = Path(os.environ["WINDIR"]) / "Fonts/meiryo.ttc"
        if QFontDatabase.addApplicationFont(str(font)) < 0:
            raise RuntimeError("Meiryo UI unavailable")
        app.setFont(QFont("Meiryo UI", 9))
        suite = loader.loadTestsFromNames(GUI)
        suite.qt_application = app
        return suite
    return loader.loadTestsFromNames(task["tests"])


def test_suite(task, out):
    suite = suite_for(task)
    planned = sorted(ids(suite))
    added = validate_ids(planned, task["kind"] == "full")
    with (out / "ids.txt").open("x", encoding="utf-8") as f:
        f.write("\n".join(planned) + "\n")
    passed = []
    samples = []

    def memory_sample():
        from PySide6.QtWidgets import QApplication
        from stage4_runtime import process_memory
        app = QApplication.instance()
        if isinstance(app, QApplication):
            widgets = len(app.allWidgets())
            roots = [type(w).__name__ for w in app.topLevelWidgets()]
        else:
            widgets, roots = 0, []
        return dict(process=process_memory(os.getpid()), widgets=widgets, roots=roots,
                    allocated_blocks=sys.getallocatedblocks(), workers=[t.name for t in threading.enumerate()])

    class Result(unittest.TextTestResult):
        def startTest(self, test):
            super().startTest(test)
            if task.get("track_memory"):
                self.before = memory_sample()
                self.start = time.perf_counter()
            print("START", test.id(), file=sys.__stdout__, flush=True)

        def stopTest(self, test):
            super().stopTest(test)
            if task.get("track_memory"):
                samples.append(dict(id=test.id(), before=self.before, after=memory_sample(),
                                    seconds=time.perf_counter() - self.start))

        def addSuccess(self, test):
            super().addSuccess(test)
            passed.append(test.id())

    with (out / "unittest.txt").open("x", encoding="utf-8", buffering=1) as f:
        result = unittest.TextTestRunner(stream=f, verbosity=2, buffer=True, resultclass=Result).run(suite)
    if task.get("track_memory"):
        write(out / "memory.json", samples)
    write(out / "passed.json", sorted(passed))
    counts = dict(planned=len(planned), ran=result.testsRun, passed=len(passed), failures=len(result.failures),
                  errors=len(result.errors), skipped=len(result.skipped), expected_failures=len(result.expectedFailures),
                  unexpected_successes=len(result.unexpectedSuccesses), added=added)
    write(out / "counts.json", counts)
    if not result.wasSuccessful() or sorted(passed) != planned or len(planned) != result.testsRun:
        raise RuntimeError(f"Unsuccessful suite: {counts}")
    return counts


def run(task, out):
    kind = task["kind"]
    if kind in ("quick", "full", "gui", "abnormal"):
        return test_suite(task, out)
    if kind == "controlled":
        from stability_clock import controlled
        return controlled(out)
    if kind == "pipes":
        from stability_anomaly import run_cases
        return run_cases(out)
    if kind == "selfcheck":
        # Run a real failing unittest in an isolated subprocess.
        if task["case"] == "failure":
            class Failing(unittest.TestCase):
                def test_intentional_failure(self):
                    self.fail("intentional harness failure")
            with (out / "unittest.txt").open("x", encoding="utf-8") as stream:
                result = unittest.TextTestRunner(stream=stream).run(unittest.defaultTestLoader.loadTestsFromTestCase(Failing))
            if not result.wasSuccessful():
                raise RuntimeError("Intentional test failed")
        elif task["case"] == "timeout":
            time.sleep(30)
        elif task["case"] == "interrupt":
            raise KeyboardInterrupt
        elif task["case"] == "missing":
            return {"required": ["missing.txt"]}
        return {"selfcheck": True}
    from stability_measure import measure
    return measure(task, out)


def main():
    if sys.stdin.buffer.read(1) != b"1":
        raise SystemExit("No ownership handshake")
    out = Path(sys.argv[1]).resolve()
    task = json.loads((out / "task.json").read_text(encoding="utf-8"))
    from PySide6 import __version__
    from PySide6.QtCore import qVersion
    from stage4_runtime import process_memory, thread_counts
    write(out / "environment.json", dict(python=sys.version, pyside=__version__, qt=qVersion(),
                                          platform=os.environ["QT_QPA_PLATFORM"], pid=os.getpid()))
    print("WORKER", task["kind"], os.getpid(), flush=True)
    with (out / "stacks.txt").open("x", encoding="utf-8") as dump:
        faulthandler.enable(file=dump)
        faulthandler.dump_traceback_later(max(0.1, task["timeout"] * .8), file=dump)
        try:
            result = run(task, out)
            workers = [t.name for t in threading.enumerate() if t is not threading.main_thread()]
            resources = dict(python_workers=workers, threads=thread_counts([os.getpid()]),
                             process=process_memory(os.getpid()))
            from PySide6.QtCore import QTimer, Qt
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if isinstance(app, QApplication):
                widgets = app.allWidgets()
                resources["widgets"] = len(widgets)
                resources["active_widget_timers"] = sum(t.isActive() for w in widgets
                                                          for t in w.findChildren(QTimer, options=Qt.FindDirectChildrenOnly))
            write(out / "resources.json", resources)
            if workers:
                raise RuntimeError(f"Remaining workers: {workers}")
            write(out / "result.json", result)
            print("FINISHED", task["kind"], flush=True)
        finally:
            faulthandler.cancel_dump_traceback_later()
            faulthandler.disable()


if __name__ == "__main__":
    main()
