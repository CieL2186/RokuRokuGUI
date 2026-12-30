"""A trial is the unit of comparison; keep raw samples alongside the summary."""
from math import ceil
from statistics import median


def stats(values):
    ordered = sorted(values)
    if not ordered:
        raise ValueError("No samples")
    n = len(ordered)
    return dict(n=n, median=median(ordered), p95=ordered[ceil(n * .95) - 1],
                p99=ordered[ceil(n * .99) - 1], max=ordered[-1],
                over50=sum(x > 50 for x in ordered), over100=sum(x > 100 for x in ordered),
                over500=sum(x > 500 for x in ordered))
