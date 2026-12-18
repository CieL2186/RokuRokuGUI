"""Run the Stage 5 test matrix, GAT comparison, and paired match benchmark."""

from argparse import ArgumentParser
from collections import Counter
import json
import os
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
from time import perf_counter

import stage4_benchmark
from analysis_soak import distribution, set_affinity


ROOT = Path(__file__).resolve().parents[2]
BASE = "b544a0c7db8a92c4399868cab06375c72b3e4b1f"
CURRENT = "analysis_mode-working-tree"
DISCOVER = r"""
import unittest

def test_ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_ids(test)
        else:
            yield test.id()

loader = unittest.TestLoader()
ids = sorted(test_ids(loader.discover("tests")))
assert not loader.errors, loader.errors
print(*ids, sep="\n")
"""
RUN_TESTS = """
import faulthandler
import sys
import unittest
faulthandler.dump_traceback_later(240)
unittest.main(module=None, argv=["unittest", *sys.argv[1:]])
"""
MATRIX_TESTS = ["test_analysis_gui", "test_search_info_gui", "test_replay_gui", "test_placement_replay_gui",
                "test_move_list_widget", "test_kifu_io_gui"]
RUN_THEME_TESTS = """
import os
from pathlib import Path
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication
from test_analysis_gui import analysis_palette

app = QApplication([])
font = Path(os.environ["WINDIR"]) / "Fonts/meiryo.ttc"
if QFontDatabase.addApplicationFont(str(font)) >= 0:
    app.setFont(QFont("Meiryo UI", 9))
app.setPalette(analysis_palette(os.environ["ROKU_ANALYSIS_TEST_THEME"] == "dark"))
""" + RUN_TESTS
FAULT_TESTS = [
    "test_analysis_controller.AnalysisControllerTest.test_coalesces_replacements_waiting_for_stop_and_discards_old_info",
    "test_analysis_controller.AnalysisControllerTest.test_bestmove_already_queued_when_replacement_requests_stop",
    "test_analysis_controller.AnalysisControllerTest.test_bad_responses_and_crash_fail_once_without_auto_restart",
    "test_analysis_controller.AnalysisControllerTest.test_stop_deadline_and_error_from_replaced_request",
    "test_analysis_gui.AnalysisGuiTest.test_failure_can_leave_and_closing_app_reaps_active_analysis",
]


def run_command(args, label, command, source=ROOT, env_overrides=None, *, timeout=300):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (source, source / "tests"))),
               PYTHONIOENCODING="utf-8", QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="1")
    if env_overrides:
        env.update(env_overrides)
    started = perf_counter()
    log = args.out / (label + ".log")
    with log.open("w", encoding="utf-8") as stream:
        print(f"{label} start", flush=True)
        result = subprocess.run([sys.executable, "-B", "-X", "faulthandler", *map(str, command)], cwd=source,
                                env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
    result.check_returncode()
    elapsed = perf_counter() - started
    print(f"{label} complete ({elapsed:.2f}s)", flush=True)
    return log


def check_tests(log, expected):
    raw = log.read_text(encoding="utf-8")
    match = re.search(r"^Ran (\d+) tests? in ([\d.]+)s$", raw, flags=re.MULTILINE)
    assert match is not None and int(match[1]) == expected, log
    assert re.search(r"^OK$", raw, flags=re.MULTILINE), log
    return {"tests": expected, "seconds": float(match[2])}


def regression(args):
    base_ids = run_command(args, "baseline-ids", ["-c", DISCOVER], args.baseline).read_text().splitlines()
    current_ids = run_command(args, "current-ids", ["-c", DISCOVER]).read_text().splitlines()
    assert (len(base_ids), len(set(base_ids)), len(current_ids), len(set(current_ids))) == (
        672, 672, args.expected_tests, args.expected_tests,
    )
    assert set(base_ids) <= set(current_ids)
    summary = {"baseline_ids": len(base_ids), "current_ids": len(current_ids), "missing_ids": []}
    summary["working_tree"] = check_tests(
        run_command(args, f"working-tree-{args.expected_tests}", ["-c", RUN_TESTS, "discover", "-s", "tests"], timeout=600),
        args.expected_tests,
    )
    summary["baseline"] = check_tests(
        run_command(args, "baseline-672", ["-c", RUN_TESTS, "discover", "-s", "tests"], args.baseline, timeout=600), 672)
    for theme in ("light", "dark"):
        for scale in ("1", "1.25", "1.5", "2"):
            name = f"gui-{theme}-{scale}"
            log = run_command(args, name, ["-c", RUN_TESTS, "test_analysis_gui"],
                              env_overrides={"QT_SCALE_FACTOR": scale, "ROKU_ANALYSIS_TEST_THEME": theme})
            summary[name] = check_tests(log, 11)
    for repeat in range(1, 11):
        name = f"fault-{repeat:02}"
        summary[name] = check_tests(run_command(args, name, ["-c", RUN_TESTS, *FAULT_TESTS]), len(FAULT_TESTS))
    return summary


def gat(args):
    summary = {}
    for name, exe in (("nnue", args.nnue), ("material", args.material)):
        log = run_command(args, f"gat-{name}", [ROOT / "tests/diagnostics/analysis_positions.py", args.gat, exe])
        summary[name] = log.read_text(encoding="utf-8").splitlines()[-1]
    return summary


def gui_matrix(args):
    ids = (args.out / "current-ids.log").read_text(encoding="utf-8").splitlines()
    expected = sum(test.split(".")[0] in MATRIX_TESTS for test in ids)
    assert expected > 52
    summary = {}
    for theme in ("light", "dark"):
        for scale in ("1", "1.25", "1.5", "2"):
            name = f"matrix-{theme}-{scale}"
            log = run_command(args, name, ["-c", RUN_THEME_TESTS, *MATRIX_TESTS],
                              env_overrides={"QT_SCALE_FACTOR": scale, "ROKU_ANALYSIS_TEST_THEME": theme})
            summary[name] = check_tests(log, expected)
    return summary


def benchmark(args):
    stage4_benchmark.REVISIONS = (BASE, CURRENT)
    raw = args.out / "match-benchmark.jsonl"
    script = ROOT / "tests/diagnostics/stage4_benchmark.py"
    # Both trees already have resident match engines. Select the resident path
    # of the existing benchmark, then label its records with the actual tree.
    launcher = (
        "from pathlib import Path; import runpy, sys; "
        "script = Path(sys.argv.pop(1)); sys.argv[0] = str(script); "
        "sys.path.insert(0, str(script.parent)); runpy.run_path(str(script), run_name='__main__')"
    )
    plies = list(range(1, 32, 2))
    with raw.open("w", encoding="utf-8") as stream:
        for trial in range(1, 9):
            order = ((BASE, args.baseline), (CURRENT, ROOT))
            for revision, tree in (order if trial % 2 else order[::-1]):
                log = run_command(args, f"match-{trial:02}-{'base' if revision == BASE else 'work'}", [
                    "-c", launcher, script, "--source", tree, "--revision", "5ebe82a", "--trial", trial, "--out", args.out,
                    "--engine", args.nnue, "--history", ROOT / "stage4-results/history.json",
                    "--plies-before", *plies,
                ], tree)
                for line in log.read_text(encoding="utf-8").splitlines():
                    if line.startswith("{"):
                        row = json.loads(line)
                        row["revision"] = revision
                        print(json.dumps(row), file=stream, flush=True)
    rows = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    assert not [row for row in rows if row["event"] == "failure"]
    assert sum(row["event"] == "move" for row in rows) == 2 * 8 * len(plies)
    return stage4_benchmark.summarize(rows)


def soak_metrics(path):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    config = rows[0]
    summary = rows[-1]
    assert summary["event"] == "summary" and summary["seconds"] >= 1800 and summary["error"] is None
    assert not summary["survivors"] and not summary["relevant_threads"]
    start = next(row for row in rows if row["event"] == "measurement_start")
    assert summary["at"] - start["at"] >= 1800
    samples = [row for row in rows if row["event"] == "resources"]
    assert {row["engine_pid"] for row in samples} == {start["initial_pid"]}
    assert summary["protocol"]["go"] == summary["protocol"]["position"] == summary["protocol"]["bestmove"]
    commands = [row for row in rows if row["event"] in ("command", "bestmove")]
    pending_stop, active_pid = None, None
    stops, natural, phase = Counter(), 0, Counter()
    position = None
    for row in commands:
        if row["event"] == "bestmove":
            assert active_pid == row["pid"]
            active_pid = None
            if row["stopped"]:
                assert pending_stop is not None
                stops[round((row["at"] - pending_stop) * 10000)] += 1
                pending_stop = None
            else:
                assert pending_stop is None
                natural += 1
        elif (command := row["command"]).startswith("position "):
            assert active_pid is None
            position = command
        elif command.startswith("go "):
            assert active_pid is None and position is not None
            active_pid = row["pid"]
            phase["placement" if len(position.partition(" moves ")[2].split()) < 12 else "battle"] += 1
            position = None
        elif command == "stop":
            assert pending_stop is None and active_pid == row["pid"]
            pending_stop = row["at"]
    assert active_pid is None and pending_stop is None and sum(stops.values()) == summary["protocol"]["stop"]
    assert summary["protocol"]["go"] == natural + sum(stops.values())

    def memory_profile(key):
        def mib(value):
            return round(value / (1024 * 1024), 2)

        numeric = ("private_bytes", "rss_bytes", "handles")
        measured = [(row["elapsed"], row[key]) for row in samples]
        blocks = []
        for start_minute in range(0, 30, 5):
            block = [value for seconds, value in measured if start_minute * 60 <= seconds < (start_minute + 5) * 60]
            blocks.append({"minutes": start_minute, "median_private_MiB": mib(median(v["private_bytes"] for v in block))})
        memory = {}
        for field in numeric:
            values = [v[field] for _, v in measured]
            display = mib if field.endswith("_bytes") else int
            memory[field] = {name: display(value) for name, value in
                             (("first", values[0]), ("min", min(values)), ("peak", max(values)), ("last", values[-1]))}
        first_at, first = measured[0]
        last_at, last = measured[-1]
        memory["cpu_core_percent"] = round((last["cpu_100ns"] - first["cpu_100ns"]) / (last_at - first_at) / 100000, 2)
        memory["5min_private_MiB"] = blocks
        pid = config["pid"] if key == "gui" else start["initial_pid"]
        threads = [row["threads"][str(pid)] for row in samples if row["threads"]]
        memory["threads"] = {"first": threads[0], "peak": max(threads), "last": threads[-1]}
        return memory

    return dict(configuration=config, summary=summary, samples=len(samples), natural=natural, search_phase=phase,
                stop_to_bestmove=distribution(stops), gui=memory_profile("gui"), engine=memory_profile("engine"))


def metrics(args):
    return {case: soak_metrics(args.out / f"nnue-{case}.jsonl") for case in ("infinite", "interactive")}


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("case", choices=("regression", "gat", "matrix", "benchmark", "metrics"))
    cli.add_argument("out", type=lambda value: Path(value).resolve())
    cli.add_argument("--baseline", type=lambda value: Path(value).resolve())
    cli.add_argument("--nnue", type=lambda value: Path(value).resolve())
    cli.add_argument("--material", type=lambda value: Path(value).resolve())
    cli.add_argument("--gat", type=lambda value: Path(value).resolve())
    cli.add_argument("--expected-tests", type=int, default=721, help="Expected count in the working-tree suite")
    cli.add_argument("--affinity", type=lambda value: int(value, 0), default=0xfff0000)
    args = cli.parse_args()
    set_affinity(args.affinity)
    args.out.mkdir(parents=True, exist_ok=True)
    results = {"regression": regression, "gat": gat, "matrix": gui_matrix,
               "benchmark": benchmark, "metrics": metrics}[args.case](args)
    (args.out / f"{args.case}.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
