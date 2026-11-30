"""Measure Python allocations for the existing undo history independently of Qt."""

import argparse
import gc
import json
from pathlib import Path
import sys
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from source.core.position import Position
from source.engine.usi_parser import move_from_usi


def report(label, position, baseline):
    held, peak = tracemalloc.get_traced_memory()
    current = tracemalloc.take_snapshot()
    growth = [
        {"file": stat.traceback[0].filename, "line": stat.traceback[0].lineno,
         "bytes": stat.size_diff, "allocations": stat.count_diff}
        for stat in current.compare_to(baseline, "lineno")[:6]
    ]
    print(json.dumps({"event": label, "plies": len(position.get_move_history()),
                      "held_bytes": held, "peak_bytes": peak, "growth": growth}))


def run(history):
    seed = json.loads(history.read_text(encoding="utf-8"))[:16]
    cycle = [move_from_usi(move) for move in ("6e5d", "5a4b", "5d6e", "4b5a")]
    tracemalloc.start()
    position = Position()
    for move in seed:
        assert position.do_move(move_from_usi(move))
    baseline = tracemalloc.take_snapshot()
    for index in range(1800):
        assert position.do_move(cycle[index % len(cycle)])
        if (index + 1) % 600 == 0:
            report("playing", position, baseline)
    position = Position()
    gc.collect()
    report("replaced", position, baseline)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path)
    run(parser.parse_args().history)
