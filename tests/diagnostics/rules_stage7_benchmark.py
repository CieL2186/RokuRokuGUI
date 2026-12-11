"""Compare both rule revisions on a common sequence, using archive checkouts."""

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
REVISIONS = ("a144f00", "09a25fc")


def child(checkout):
    sys.path.insert(0, checkout)
    os.environ["QT_QPA_PLATFORM"] = "windows"
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import QApplication
    from source.core.position import Position
    from source.engine.usi_parser import move_from_usi
    from source.engine.search_limits import SearchMode, SearchSettings
    from source.gui.main_window import MainWindow

    history = json.loads((ROOT / "stage4-results/nnue-mate-history.json").read_text(encoding="utf-8"))
    app = QApplication([])
    window = MainWindow()
    window.show()
    controller = window.controller
    move_ns, legal_ns, candidate_ns, enumerate_ns = [], [], [], []
    cases = {}

    def wait_for(predicate):
        deadline = time.monotonic() + 15
        while not predicate():
            if time.monotonic() >= deadline:
                raise TimeoutError(controller._status_text)
            app.processEvents()
            time.sleep(.001)

    with redirect_stdout(io.StringIO()):
        controller.new_game_from_settings({})
        for index, text in enumerate(history[:40]):
            move = move_from_usi(text)
            position = controller.position
            assert position.is_legal_move(move)
            if index >= 12:
                start = perf_counter_ns()
                for _ in range(100):
                    assert position.is_legal_move(move)
                legal_ns.append((perf_counter_ns()-start)/100)
                if not move.is_drop:
                    start = perf_counter_ns()
                    for _ in range(100):
                        position.get_legal_moves_from(move.from_square)
                    candidate_ns.append((perf_counter_ns()-start)/100)
                start = perf_counter_ns()
                for _ in range(30):
                    moves = position.get_all_legal_moves()
                enumerate_ns.append((perf_counter_ns()-start)/30)
                cases[str(index)] = len(moves)
            app.processEvents()
            start = perf_counter_ns()
            assert controller.submit_human_move(move), text
            app.processEvents()
            move_ns.append(perf_counter_ns()-start)
        probe = Position()
        for text in history[:40]:
            assert probe.do_move(move_from_usi(text))
        assert probe.get_board() == controller.position.get_board()
        record = (ROOT / "docs/探索設定-第5段階の検証.md").read_text(encoding="utf-8")
        escape = Position()
        for text in record.split("```text\n", 1)[1].split("```", 1)[0].split():
            assert escape.do_move(move_from_usi(text))
        start = perf_counter_ns()
        for _ in range(100):
            mate = escape.is_checkmate("black")
        escape_mate_ns = (perf_counter_ns()-start)/100
        cases["escape48_mate"] = mate
        engine = ROOT.parent / "RokuRokuShogi_nnue/build/NNUE/YaneuraOu-NNUE.exe"
        events = []
        log = controller._debug_log_callback

        def observe(message):
            events.append((message, perf_counter_ns()))
            log(message)

        controller._debug_log_callback = observe
        ticks = []
        timer = QTimer()
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        timer.timeout.connect(lambda: ticks.append(perf_counter_ns()))
        timer.start(25)
        start = perf_counter_ns()
        controller.new_game_from_settings(dict(black_player="AI", black_engine_path=str(engine),
                                               black_search_settings=SearchSettings(SearchMode.DEPTH, 1)))
        wait_for(lambda: len(controller.position.move_history) == 1)
        timer.stop()
        assert any("> go depth 1" in message for message, _ in events)
        sent = next(ns for message, ns in events if "> go depth 1" in message)
        received = next(ns for message, ns in events if "< bestmove " in message)
        retire = perf_counter_ns()
        window.close()
        wait_for(lambda: not window.isVisible() and not controller._engines)
        reaped = perf_counter_ns()
    print(json.dumps({"cases": cases, "samples": {"move_commit_and_events_ms": [n/1e6 for n in move_ns],
                      "individual_legal_ms": [n/1e6 for n in legal_ns],
                      "board_candidates_ms": [n/1e6 for n in candidate_ns],
                      "full_move_enumeration_ms": [n/1e6 for n in enumerate_ns],
                      "escape48_mate_ms": [escape_mate_ns/1e6],
                      "initialization_to_go_ms": [(sent-start)/1e6],
                      "startup_event_gap_ms": [(after-before)/1e6 for before, after in zip(ticks, ticks[1:])],
                      "go_to_bestmove_ms": [(received-sent)/1e6],
                      "close_to_reap_ms": [(reaped-retire)/1e6]}}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", nargs="?", type=Path)
    parser.add_argument("--child")
    parser.add_argument("--trials", default=10, type=int)
    args = parser.parse_args()
    if args.child:
        child(args.child)
        return
    with TemporaryDirectory(prefix="rokuroku-rules-") as temporary, args.out.open("w", encoding="utf-8") as out:
        folders = {}
        for revision in REVISIONS:
            archive = subprocess.check_output(["git", "archive", "--format=zip", revision], cwd=ROOT)
            folders[revision] = Path(temporary) / revision
            with ZipFile(io.BytesIO(archive)) as bundle:
                bundle.extractall(folders[revision])
        for trial in range(args.trials + 1):
            for revision in REVISIONS[::1 if trial % 2 else -1]:
                run = subprocess.check_output(
                    [sys.executable, str(Path(__file__).resolve()), "--child", str(folders[revision])],
                    cwd=folders[revision], timeout=60,
                )
                data = json.loads(run.splitlines()[-1])
                values = data["samples"]
                record = dict(trial=trial, warmup=trial == 0, revision=revision,
                              cases=data["cases"],
                              samples=values, medians={key: statistics.median(samples)
                                                       for key, samples in values.items()})
                print(json.dumps(record), file=out, flush=True)


if __name__ == "__main__":
    main()
