"""Exercise a finite child holding one pipe and a delayed process launch."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, enumerate as threads
from time import perf_counter
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from qt_test_support import wait_for_qt
from source.engine.usi_transport import UsiTransport, Timeouts, State
from stage4_runtime import process_memory, same_process

# The child has its own finite lifetime, even when the runner is interrupted.
FIXTURE = """
import subprocess,sys,time
from pathlib import Path
for line in sys.stdin:
    if line.strip() == 'usi':
        print('id name Pipe fixture', flush=True)
        print('usiok', flush=True)
    elif line.strip() == 'isready':
        print('readyok', flush=True)
    elif line.strip() == 'quit':
        channel = sys.argv[2]
        child = subprocess.Popen([sys.executable, '-B', '-c', 'import time;time.sleep(1.35)'],
            stdin=subprocess.DEVNULL, stdout=None if channel in ('stdout', 'both', 'crash') else subprocess.DEVNULL,
            stderr=None if channel in ('stderr', 'both', 'crash') else subprocess.DEVNULL)
        Path(sys.argv[1]).write_text(str(child.pid))
        if channel == 'crash':
            raise SystemExit(7)
        break
"""


def wait(predicate, seconds=5):
    assert wait_for_qt(predicate, seconds=seconds)


def snapshot(transport):
    return dict(state=transport.state.name, reaped=transport.reaped, pid=transport.process_id,
                threads=[x.name for x in threads() if x.name.startswith("usi-")])


def pipe_case(folder, channel):
    pid_file = folder / "pid"
    transport = UsiTransport(sys.executable, ("-B", "-u", "-c", FIXTURE, str(pid_file), channel),
                             timeouts=Timeouts(startup_ms=1000, initialization_ms=3000, stop_ms=300, quit_ms=300))
    transport.start()
    try:
        wait(lambda: transport.state is State.CONFIGURING)
        transport.initialize()
        wait(lambda: transport.state is State.READY)
        pid = transport.process_id
        birth = process_memory(pid)["created_100ns"]
        start = perf_counter()
        transport.close()
        wait(lambda: pid_file.exists() and pid_file.read_text().isdigit())
        child = int(pid_file.read_text())
        child_birth = process_memory(child)["created_100ns"]
        wait(lambda: not same_process(pid, birth))
        parent_end = perf_counter()
        wait_for_qt(lambda: transport.reaped, seconds=.45)
        pending = snapshot(transport)
        pending["child_alive"] = bool(same_process(child, child_birth))
        wait(lambda: transport.reaped)
        finished = perf_counter()
        wait(lambda: not same_process(child, child_birth))
        events = [event.kind.name for event in transport.poll()]
        assert events[-1] == "FINISHED"
        if channel == "none":
            assert "ERROR" not in events
        else:
            assert pending["reaped"] and pending["child_alive"]
            assert events.count("ERROR") == 1
        return dict(channel=channel, parent=[pid, birth], child=[child, child_birth],
                    engine_exit_ms=(parent_end - start) * 1000, reap_ms=(finished - start) * 1000,
                    pending=pending, events=events, final=snapshot(transport))
    finally:
        transport.close()
        assert transport.join(5)


def launch_case(cancel=True):
    entered, release = Event(), Event()
    launch = subprocess.Popen
    owned = []

    def gate(*args, **kwargs):
        entered.set()
        if not release.wait(3):
            raise OSError("launch gate deadline")
        process = launch(*args, **kwargs)
        owned.append((process.pid, process_memory(process.pid)["created_100ns"]))
        return process

    ticks = []
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(perf_counter()))
    timer.start(10)
    transport = UsiTransport(sys.executable, ("-B", "-u", "-c", "import sys;sys.stdin.readline()"),
                             timeouts=Timeouts(startup_ms=120, initialization_ms=500, stop_ms=250, quit_ms=300))
    try:
        with patch("source.engine.usi_transport.subprocess.Popen", gate):
            transport.start()
            wait(entered.is_set)
            start = perf_counter()
            if cancel:
                transport.close()
            wait_for_qt(lambda: transport.reaped, seconds=.45)
            pending = snapshot(transport)
            assert pending["state"] == "STARTING" and not pending["reaped"] and pending["pid"] is None
            release.set()
            wait(lambda: transport.reaped)
            assert ticks and len(owned) == 1 and not same_process(*owned[0])
            events = [event.kind.name for event in transport.poll()]
            assert events == (["STARTED", "FINISHED"] if cancel else ["STARTED", "ERROR", "FINISHED"])
            return dict(channel="startup" if cancel else "startup-timeout", pending=pending, ticks=len(ticks),
                        reap_ms=(perf_counter()-start)*1000, engine=owned[0], events=events, final=snapshot(transport))
    finally:
        release.set()
        timer.stop()
        transport.close()
        assert transport.join(5)


def run_cases(out):
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    count = 0
    with (out / "cases.jsonl").open("x", encoding="utf-8") as log:
        for i in range(3):
            for channel in ("none", "stdout", "stderr", "both", "crash", "startup", "startup-timeout"):
                with TemporaryDirectory() as temp:
                    row = (launch_case(channel == "startup") if channel.startswith("startup")
                           else pipe_case(Path(temp), channel))
                assert not row["final"]["threads"] and row["final"]["reaped"]
                print(json.dumps(dict(trial=i, **row)), file=log, flush=True)
                count += 1
    return dict(cases=count, required=["cases.jsonl"])
