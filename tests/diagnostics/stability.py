"""Windows verification entry point. See docs/stability.md for profiles and input paths."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from stability_job import OwnedJob
from stability_worker import HERE, ROOT, QUICK, ABNORMAL, validate_ids, write
from stage4_runtime import process_memory

WORKER = HERE / "stability_worker.py"
TESTS = ("quick", "full", "abnormal", "gui")
COMMON = ("task.json", "environment.json", "console.log", "stacks.txt", "resources.json", "result.json")
BASELINE = "d3e0a401077a1071cf21a19ba05423afc9c9825d"


def stamp():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def inventory(folder):
    return {f.relative_to(folder).as_posix(): sha(f) for f in sorted(folder.rglob("*"))
            if f.is_file() and f.name != "status.json"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_worker(folder, task):
    result = read(folder / "result.json")
    files = list(COMMON) + result.get("required", [])
    for name in files:
        f = folder / name
        require(f.is_file() and (name == "stacks.txt" or f.stat().st_size > 0), f"Missing or empty {name}")
    require(not read(folder / "resources.json")["python_workers"], "Remaining Python workers")
    require(not list(folder.rglob("*.tmp")), "Remaining temporary files")
    for path in (folder / "temp").rglob("*"):
        if path.is_file():
            require(task["kind"] in TESTS and path.name in ("prefs.ini", "settings.ini"),
                    f"Unexpected residual: {path}")
    if task["kind"] in TESTS:
        ids = (folder / "ids.txt").read_text(encoding="utf-8").splitlines()
        validate_ids(ids, task["kind"] == "full")
        if task.get("track_memory"):
            samples = read(folder / "memory.json")
            require(sorted(row["id"] for row in samples) == ids, "Missing per-test memory samples")
        require(ids == read(folder / "passed.json"), "Missing success records")
        require(result == read(folder / "counts.json") and result["passed"] == result["ran"] == len(ids),
                "Inconsistent counts")
        require(not any(result[k] for k in ("failures", "errors", "skipped", "expected_failures",
                                            "unexpected_successes")), "Unsuccessful tests")
        require((folder / "unittest.txt").read_text(encoding="utf-8").rstrip().endswith("OK"),
                "Unfinished unittest log")
    return result


def execute(folder, task):
    folder.mkdir()
    write(folder / "task.json", task)
    env = dict(os.environ, PYTHONUTF8="1", QT_QPA_PLATFORM=task["platform"],
               QT_SCALE_FACTOR=str(task.get("scale", 1)), QT_SCALE_FACTOR_ROUNDING_POLICY="PassThrough",
               ROKU_ANALYSIS_TEST_THEME=task.get("theme", "light"))
    temp = folder / "temp"
    temp.mkdir()
    env["TMP"] = env["TEMP"] = str(temp)
    command = [sys.executable, "-B", "-u", str(WORKER), str(folder)]
    record = dict(started=stamp(), command=command, task=task, state="failed")
    start = time.perf_counter()
    try:
        with (folder / "console.log").open("xb") as log, OwnedJob() as job:
            child = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.PIPE, stdout=log,
                                     stderr=subprocess.STDOUT, env=env)
            record["pid"] = child.pid
            try:
                job.attach(child)
                child.stdin.write(b"1")
                child.stdin.close()
                child.wait(timeout=task["timeout"])
                record["exit_code"] = child.returncode
                record["job"] = job.counts()
                require(child.returncode == 0, f"Worker exited with {child.returncode}")
                require(not record["job"]["active"], "Owned processes still active")
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                record["state"] = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "interrupted"
                record["job"] = job.counts()
                record["process"] = process_memory(child.pid)
                if isinstance(error, KeyboardInterrupt):
                    raise
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
                record["exit_code"] = child.returncode
        if record["state"] != "timeout":
            record["result"] = validate_worker(folder, task)
            record["state"] = "passed"
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
    finally:
        record["finished"] = stamp()
        record["seconds"] = round(time.perf_counter() - start, 4)
        record["files"] = inventory(folder)
        record["remaining_temp_files"] = [name for name in record["files"] if name.startswith("temp/")]
        write(folder / "status.json", record)
        print(folder.name, record["state"], record["seconds"], record.get("error", ""), flush=True)
    return record


def verify(folder):
    root = read(folder / "run.json")
    report = read(folder / "summary.json")
    require(report["state"] == "passed" and root["id"] == folder.name, "Run incomplete or unsuccessful")
    require(sha(folder / "run.json") == report["manifest"], "Manifest changed")
    require(set(root["tasks"]) == set(report["tasks"]), "Incomplete task list")
    for name, task in root["tasks"].items():
        path = folder / name
        status = read(path / "status.json")
        require(status["state"] == "passed" and status["exit_code"] == 0 and not status["job"]["active"], name)
        require(status["task"] == task == read(path / "task.json"), f"Task changed: {name}")
        require(report["tasks"][name] == sha(path / "status.json"), f"Status changed: {name}")
        require(status["files"] == inventory(path), f"Missing or modified evidence: {name}")
        require(validate_worker(path, task) == status["result"], f"Result mismatch: {name}")
    return len(root["tasks"])


def task(kind, **options):
    return {"kind": kind, "platform": "windows", "timeout": 450, **options}


def tasks_for(args):
    profile = args.profile
    plan = {}
    if profile == "quick":
        tests = list(dict.fromkeys((*QUICK, *args.test)))
        plan["quick"] = task("quick", tests=tests)
    if profile == "profile":
        for trial in range(1, args.repeats + 1):
            for workload in ("flood", "shared", "distinct", "dense"):
                options = {"dense": args.dense} if workload == "dense" else {}
                plan[f"{workload}-{trial}"] = task("profile", workload=workload, **options)
    if profile in ("pressure", "pressure-check"):
        plan["mixed"] = task("mixed", engine=args.nnue, dense=args.dense, timed_match=True,
                             seconds=1800 if profile == "pressure" else 0, timeout=2400)
        if profile == "pressure-check":
            plan["mixed"]["rounds"] = 2
    if profile == "test-memory":
        for platform in ("windows", "offscreen"):
            plan["full-" + platform] = task("full", platform=platform, track_memory=True, timeout=900)
    if profile == "memory-long":
        plan["mixed"] = task("mixed", engine=args.nnue, rounds=750, seconds=1800, timeout=3000, timed_match=True)
    if profile == "memory-short":
        for trial in range(1, args.repeats + 1):
            for mode in ("match", "study", "record", "mixed"):
                plan[f"{mode}-{trial}"] = task("mixed", engine=args.nnue, rounds=12, timed_match=True,
                                               workload=mode, trace=True)
    if profile in ("full", "release"):
        for platform in ("windows", "offscreen"):
            plan["full-" + platform] = task("full", platform=platform)
    if profile in ("gui", "release"):
        for theme in ("light", "dark"):
            for scale in (1, 1.25, 1.5, 2):
                plan[f"gui-{theme}-{scale}"] = task("gui", platform="offscreen", theme=theme, scale=scale)
    if profile in ("clock", "release"):
        plan["controlled"] = task("controlled")
        plan["clock"] = task("clock", engine=args.nnue)
    if profile in ("abnormal", "release"):
        plan["abnormal"] = task("abnormal", tests=ABNORMAL)
        plan["pipes"] = task("pipes")
    if profile in ("compat", "release"):
        plan["archive"] = task("archive")
        plan["gat"] = task("gat", engine=args.nnue, material=args.material, gat=args.gat)
        plan["wdl"] = task("wdl", wdl=args.wdl, seconds=0, games=3)
        for label in ("nnue", "material"):
            plan["study-" + label] = task("study", engine=getattr(args, label), seconds=25)
    if profile in ("measure", "release"):
        for r in range(1, args.repeats + 1):
            for kind in ("match", "flood", "shared", "distinct", "dense", "memory"):
                parameters = {"dense": args.dense} if kind == "dense" else {}
                if kind in ("match", "memory"):
                    parameters["engine"] = args.nnue
                if kind == "memory":
                    parameters["rounds"] = 12
                plan[f"{kind}-{r}"] = task(kind, **parameters)
        if profile == "release":
            plan["material"] = task("match", engine=args.material)
    if profile == "compat":
        plan["match-material"] = task("match", engine=args.material)
    if profile == "soak":
        plan["mixed"] = task("mixed", engine=args.nnue, seconds=1800, timeout=2000, timed_match=True)
    if profile == "rehearsal":
        for label in ("research", "mixed"):
            plan[label] = task(label, engine=args.nnue, rounds=3)
    if profile in ("endurance", "release"):
        plan["endurance-a"] = task("wdl", wdl=args.wdl, seconds=1800, games=1, timeout=2000)
        for label in ("research", "mixed"):
            plan[label] = task(label, engine=args.nnue, seconds=1800, timeout=2000)
    return plan


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def manifest(folder, plan, profile):
    from stability_measure import engine_files

    changes = git("status", "--porcelain", "--untracked-files=all", "--", "source", "tests", "main.py")
    inputs = {}
    for t in plan.values():
        for key in ("engine", "material", "gat", "dense", "wdl"):
            if t.get(key):
                path = Path(t[key])
                if key in ("engine", "material"):
                    files = engine_files(path)
                else:
                    files = sorted(path.rglob("*")) if path.is_dir() else [path]
                for f in files:
                    if f.is_file() and str(f) not in inputs:
                        inputs[str(f)] = sha(f)
    code = {p.relative_to(ROOT).as_posix(): sha(p) for base in ("source", "tests")
            for p in (ROOT / base).rglob("*.py")}
    for path in (ROOT / "main.py", HERE / "baseline-872.txt"):
        code[path.relative_to(ROOT).as_posix()] = sha(path)
    return dict(id=folder.name, profile=profile, started=stamp(), base=BASELINE,
                commit=git("rev-parse", "HEAD").decode().strip(), dirty=bool(git("status", "--porcelain")),
                code_dirty=bool(changes), diff_sha256=hashlib.sha256(git("diff", "HEAD", "--binary")).hexdigest(),
                python=sys.version, tasks=plan, inputs=inputs, code=code)


def run(plan, profile, root):
    folder = root.resolve() / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex)
    folder.mkdir(parents=True)
    print("RUN", folder, flush=True)
    info = manifest(folder, plan, profile)
    write(folder / "run.json", info)
    done = {}
    for name, task in plan.items():
        status = execute(folder / name, task)
        done[name] = sha(folder / name / "status.json")
        if status["state"] != "passed":
            break
    passed = len(done) == len(plan) and status["state"] == "passed"
    if passed and "full-windows" in plan:
        passed = (folder / "full-windows/ids.txt").read_bytes() == (folder / "full-offscreen/ids.txt").read_bytes()
    if passed:
        passed = all(sha(Path(path)) == digest for path, digest in info["inputs"].items())
    if passed:
        passed = all(sha(ROOT / path) == digest for path, digest in info["code"].items())
    write(folder / "summary.json", dict(state="passed" if passed else "failed", finished=stamp(),
                                         manifest=sha(folder / "run.json"), tasks=done))
    if passed:
        verify(folder)
    return folder, passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=["quick", "full", "gui", "clock", "abnormal", "compat",
                                             "measure", "profile", "pressure", "pressure-check",
                                             "memory-short", "memory-long", "test-memory",
                                             "rehearsal", "soak", "endurance", "release", "verify", "compare"])
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts" / "stability")
    parser.add_argument("--run", type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--test", action="append", default=[])
    parser.add_argument("--repeats", type=int, default=3)
    for name in ("nnue", "material", "gat", "wdl", "dense"):
        parser.add_argument("--" + name, type=lambda s: str(Path(s).resolve(strict=True)))
    args = parser.parse_args()
    if args.profile == "compare":
        if not args.run or not args.reference:
            parser.error("--run and --reference required")
        from stability_compare import compare
        print(json.dumps(compare(args.reference.resolve(), args.run.resolve()), indent=2))
        return
    if args.profile == "verify":
        if not args.run:
            parser.error("--run required")
        print("VERIFIED", verify(args.run.resolve()))
        return
    if not __debug__:
        parser.error("Assertions must be enabled")
    if args.repeats <= 0 or (args.profile == "release" and args.repeats < 3):
        parser.error("Invalid number of repetitions")
    plan = tasks_for(args)
    for item in plan.values():
        for key in ("engine", "material", "gat", "wdl", "dense"):
            if key in item and not item[key]:
                parser.error("Missing input for " + item["kind"] + ": " + key)
    _, passed = run(plan, args.profile, args.out)
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
