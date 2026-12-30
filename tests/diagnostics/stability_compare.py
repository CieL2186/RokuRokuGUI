"""Compare verified measurement runs without pooling timer ticks across trials."""
from collections import defaultdict
import json
from statistics import median

from stability import read, require, verify


def memory(folder):
    with (folder / "events.jsonl").open(encoding="utf-8") as stream:
        rows = [row for row in map(json.loads, stream) if row["event"] == "sample"]
    cycle = [row for row in rows if row["stage"] == "cycle"]
    step = len(cycle) // 2
    require(step > 0, "Too few cycles")
    values = {}
    for field in ("private_bytes", "rss_bytes"):
        series = [row["gui"][field] / 2**20 for row in rows]
        values[field + "_peak_mib"] = max(series)
        values[field + "_growth_mib"] = cycle[-1]["gui"][field] / 2**20 - series[0]
        delta = cycle[-1]["gui"][field] - cycle[step - 1]["gui"][field]
        values[field + "_mib_per_cycle"] = delta / (len(cycle) - step) / 2**20
    return values


def collect(folder):
    verify(folder)
    manifest = read(folder / "run.json")
    data = defaultdict(list)
    conditions = {}
    for name, task in manifest["tasks"].items():
        if task["kind"] not in ("match", "flood", "shared", "distinct", "dense", "memory"):
            continue
        prefix = name.rsplit("-", 1)[0] if name.rsplit("-", 1)[-1].isdigit() else name
        results = read(folder / name / "result.json")
        conditions[name] = (task, read(folder / name / "environment.json"))
        for metric, row in results["metrics"].items():
            for key in ("median", "p95", "p99", "max"):
                data[f"{prefix}/{metric}/{key}"].append(row[key])
            if metric == "ticks":
                for key in ("over50", "over100", "over500"):
                    data[f"{prefix}/{metric}/{key}_percent"].append(100 * row[key] / row["n"])
        if task["kind"] == "memory":
            for key, value in memory(folder / name).items():
                data[f"{prefix}/{key}"].append(value)
    require(data, "No repeated measurements")
    for _, environment in conditions.values():
        environment.pop("pid")
    return (manifest["inputs"], conditions), data


def compare(reference, candidate):
    inputs, base = collect(reference)
    other, now = collect(candidate)
    require(inputs == other and base.keys() == now.keys(), "Different workload or environment")
    output = {}
    for key, values in sorted(base.items()):
        center = median(values)
        width = max(abs(x - center) for x in values)
        result = median(now[key])
        output[key] = dict(n=len(values), median=center, lower=min(values), upper=max(values),
                           observed_width=width, candidate_median=result,
                           outside_observed_band=abs(result - center) > width)
    return output
