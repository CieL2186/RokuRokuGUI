"""Summarize the stage 7 Windows GUI and benchmark JSONL logs."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
from statistics import correlation, median


def load(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def stats(values):
    return [round(item, 3) for item in (min(values), median(values), max(values))] if values else []


def gui(rows, cores):
    trial, = (row for row in rows if row["event"] == "trial")
    pid = str(trial["pid"])
    games = [row for row in rows if row["event"] == "game"]
    snapshots = [row for row in rows if row["event"] == "snapshot"]
    reaped = [row for row in snapshots if row["label"] == "reaped"]
    assert all(set(row["processes"]) == {pid} and row["ai_threads"] == 0 for row in reaped)
    periodic = [row for row in snapshots if row["label"] in ("periodic", "ready")]
    engine_samples = [sample for row in periodic for key, sample in row["processes"].items() if key != pid]
    cpu = {"gui": [], "engine": []}
    previous = {}
    for row in snapshots:
        for observed_pid, sample in row["processes"].items():
            key = (observed_pid, sample["created_100ns"])
            before = previous.get(key)
            previous[key] = (row["ns"], sample["cpu_100ns"])
            if before and row["ns"] - before[0] >= 1_000_000_000:
                percent = (sample["cpu_100ns"] - before[1]) * 10_000 / (row["ns"] - before[0]) / cores
                cpu["gui" if observed_pid == pid else "engine"].append(percent)

    def samples(points):
        return {key: stats([sample[key] / scale for sample in points if sample[key] is not None])
                for key, scale in (("private_bytes", 2**20), ("rss_bytes", 2**20), ("handles", 1))}

    idle = [row["processes"][pid] for row in reaped]
    log_sizes = [row["log_blocks"] for row in reaped]
    idle_private = [sample["private_bytes"] / 2**20 for sample in idle]
    quartiles = [round(median(idle_private[index*len(idle)//4:(index+1)*len(idle)//4]), 3)
                 for index in range(4) if index*len(idle)//4 < (index+1)*len(idle)//4]
    return dict(trial=trial, endings=Counter(row["reason"] for row in games),
                snapshots=Counter(row["label"] for row in snapshots),
                gui_private_quartile_medians=quartiles,
                gui_after_reap=samples(idle), engine=samples(engine_samples),
                gui_threads=stats([row["threads"][pid] for row in snapshots if row["threads"]]),
                engine_threads=stats([count for row in periodic if row["threads"]
                                      for key, count in row["threads"].items() if key != pid]),
                concurrent_ai_threads=stats([row["ai_threads"] for row in snapshots]),
                log_blocks=[log_sizes[0], log_sizes[-1]],
                log_private_correlation=round(correlation(log_sizes, idle_private), 3)
                if len(set(log_sizes)) > 1 and len(set(idle_private)) > 1 else None,
                cpu_percent={key: stats(values) for key, values in cpu.items()},
                gaps=[row for row in rows if row["event"] == "gaps"],
                over_limit=[row for row in rows if row["event"] == "pulse_exceeded"])


def benchmark(rows):
    measured = [row for row in rows if not row["warmup"]]
    revisions = ("a144f00", "09a25fc")
    if {row["revision"] for row in measured} != set(revisions):
        return {}
    by_revision = {key: sorted((row for row in measured if row["revision"] == key), key=lambda row: row["trial"])
                   for key in revisions}
    main, mate = by_revision.values()
    assert [row["trial"] for row in main] == [row["trial"] for row in mate]
    return {key: {
        "main_ms": round(median(row["medians"][key] for row in main), 6),
        "mate_ms": round(median(row["medians"][key] for row in mate), 6),
        "paired_delta_ms": round(median(after["medians"][key] - before["medians"][key]
                                        for before, after in zip(main, mate)), 6),
    } for key in main[0]["medians"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("gui", "benchmark"))
    parser.add_argument("input", type=Path)
    parser.add_argument("--cores", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()
    rows = load(args.input)
    data = gui(rows, args.cores) if args.kind == "gui" else benchmark(rows)
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
