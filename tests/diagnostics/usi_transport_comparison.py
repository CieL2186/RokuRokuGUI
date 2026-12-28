"""Compare standalone transport with the current AIWorker on disposable engine copies."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import threading
from time import perf_counter_ns
import subprocess
from unittest.mock import patch

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from qt_test_support import wait_for_qt
from source.core.position import Position
from source.engine.ai_worker import AIWorker, EngineSearch
from source.engine.search_info import SearchContext, SearchEngine, SearchMailbox, SearchPosition
from source.engine.search_request import SearchRequest
from source.engine.usi_parser import USIIdentity
from source.engine.match_transport import MatchTransport
from source.engine.usi_transport import Kind, SearchKey, UsiTransport
from stage4_runtime import process_memory, same_process


class Commands(QObject):
    search = Signal(object)
    stop = Signal()
    close = Signal(object)


def copy_engine(name, folder):
    if name == "nnue":
        path = ROOT.parent / "RokuRokuShogi_nnue/build/NNUE"
        exe = "YaneuraOu-NNUE.exe"
        files = [Path("eval/nn.bin")]
    else:
        path = ROOT.parent / "RokuRokuShogi-after_GPW/build/Material"
        exe = "YaneuraOu-Debug-Material.exe"
        files = []
    files.extend([Path(exe), *(p.relative_to(path) for p in path.glob("*.dll"))])
    files.extend(Path(p) for p in ("engine_options.txt", "engine_name.txt") if (path / p).is_file())
    hashes = {}
    for file in files:
        target = folder / file
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path / file, target)
        with (path / file).open("rb") as f:
            hashes[file] = hashlib.file_digest(f, "sha256").hexdigest()
        with target.open("rb") as f:
            assert hashlib.file_digest(f, "sha256").hexdigest() == hashes[file]
    return str(folder / exe), path, hashes


def run(backend, name, directory):
    app = QApplication.instance() or QApplication([])
    parent = os.getpid()
    errors, moves, stopped, ready, sent, received = [], [], [], [], [], []
    ticks, samples, polls = [], [], []
    last = perf_counter_ns()
    trace = []
    if name in ("nnue", "material"):
        path, source, hashes = copy_engine(name, directory)
        args = ()
    else:
        path = sys._base_executable
        if name == "stop":
            args = ("-u", str(ROOT / "tests/fixtures/usi_engine.py"), "hold")
        else:
            args = ("-u", str(ROOT / "tests/fixtures/search_info_engine.py"), name,
                    str(directory / "gate"), str(directory / "commands.txt"))
    timer = QTimer()
    timer.setInterval(5)
    def sample():
        nonlocal last
        now = perf_counter_ns()
        ticks.append((now - last) / 1e6)
        last = now
        samples.append(process_memory(parent))
    timer.timeout.connect(sample)
    wire = []
    original_wire = MatchTransport._wire

    def observe(transport, direction, line, stamp):
        if direction == ">" and line.startswith("go "):
            sent.append(stamp)
        if direction == "<" and line.startswith("bestmove "):
            received.append(stamp)
        original_wire(transport, direction, line, stamp)

    if backend == "adapter":
        worker = AIWorker("black", path, arguments=args)
        channel = Commands()
        channel.search.connect(worker.search)
        channel.stop.connect(worker.stop_search)
        channel.close.connect(worker.shutdown)
        worker.finished.connect(worker.deleteLater)
        worker.ready.connect(ready.append)
        worker.move_ready.connect(lambda request, move: moves.append(move.to_usi()))
        worker.resigned.connect(lambda request: moves.append("resign"))
        worker.search_stopped.connect(stopped.append)
        worker.error.connect(lambda request, message: errors.append(message))
        generation = 1
    else:
        transport = UsiTransport(path, args)
        generation = transport.generation
    def pump():
        started = perf_counter_ns()
        for event in transport.poll():
            if event.kind is Kind.USI_OK:
                options = ("setoption name RokuRokuShowWDL value true",) if name.startswith("wdl") else ()
                transport.initialize(options)
            elif event.kind is Kind.READY:
                ready.append(event.pid)
            elif event.kind is Kind.GO:
                sent.append(event.clock_ns)
            elif event.kind is Kind.BESTMOVE:
                received.append(event.clock_ns)
                moves.append(event.text.split()[0])
                trace.append(event.update.snapshot)
            elif event.kind is Kind.STOPPED:
                received.append(event.clock_ns)
                stopped.append(event.key)
            elif event.kind is Kind.ERROR:
                errors.append(event.text)
        polls.append((perf_counter_ns() - started) / 1e6)
    def wait(condition):
        def check():
            if backend != "adapter":
                pump()
            return bool(errors) or condition()
        assert wait_for_qt(check, seconds=20), (name, backend, wire, moves)
        assert not errors, errors
    original_launch = subprocess.Popen

    class RecordingPipe:
        def __init__(self, stream):
            self.stream = stream
            self.pending = bytearray()

        def write(self, data):
            size = self.stream.write(data)
            self.pending.extend(data[:size])
            while b"\n" in self.pending:
                line, _, self.pending = self.pending.partition(b"\n")
                wire.append(line.decode("ascii"))
            return size

        def close(self):
            self.stream.close()

    def launch(*args, **kwargs):
        process = original_launch(*args, **kwargs)
        process.stdin = RecordingPipe(process.stdin)
        return process

    with patch.object(MatchTransport, "_wire", observe), \
            patch("source.engine.usi_transport.subprocess.Popen", launch):
        last = perf_counter_ns()
        sample()
        timer.start()
        before = perf_counter_ns()
        if backend == "adapter":
            worker.start_match(generation)
        else:
            transport.start()
        try:
            wait(lambda: bool(ready))
            startup = (perf_counter_ns() - before) / 1e6
            pid = ready[0]
            started = process_memory(pid)
            assert started
            timings = []
            limits = ["go infinite", "go depth 2"] if name == "stop" else [
                "go movetime 500", "go depth 2", "go nodes 12000"]
            if name == "wdl_flood":
                limits = ["go nodes 12000"] * 3
            for index, go in enumerate(limits, 1):
                ctx = SearchContext(index, SearchEngine(generation, USIIdentity()),
                                    SearchPosition.capture(Position()), 0, phase_ply=1)
                mailbox = SearchMailbox(ctx)
                key = SearchKey(generation, 1, index)
                position = "position startpos"
                if backend == "adapter":
                    channel.search.emit(EngineSearch(SearchRequest(1, index, "black"), position, go,
                                                      response_timeout_ms=15000, info_mailbox=mailbox))
                else:
                    transport.search(key, ctx, position, go, timeout_ms=15000, wdl_enabled=name.startswith("wdl"))
                wait(lambda: len(sent) == index)
                if go == "go infinite":
                    if backend == "adapter":
                        channel.stop.emit()
                    else:
                        assert transport.stop(key)
                    wait(lambda: bool(stopped))
                else:
                    wait(lambda: len(moves) == index - len(stopped))
                    if backend == "adapter":
                        trace.append(mailbox.read().snapshot)
                timings.append(dict(go=go, response_ms=(received[-1] - sent[-1]) / 1e6,
                                    delivery_ms=(perf_counter_ns() - received[-1]) / 1e6))
            assert len(ready) == 1
            closing = perf_counter_ns()
            if backend == "adapter":
                channel.close.emit("draw")
                wait(lambda: worker._transport.reaped and not isValid(worker))
            else:
                transport.close("draw")
                wait(lambda: transport.join(0))
                assert not any(t.name.startswith(f"usi-{generation}-") for t in threading.enumerate())
            elapsed = (perf_counter_ns() - closing) / 1e6
            assert same_process(pid, started["created_100ns"]) is None
        finally:
            timer.stop()
            if backend == "adapter":
                if isValid(worker):
                    channel.close.emit(None)
                    assert wait_for_qt(lambda: not isValid(worker), seconds=5)
            else:
                transport.close()
                assert transport.join(5)
    if name in ("nnue", "material"):
        for file, expected in hashes.items():
            with (source / file).open("rb") as f:
                assert hashlib.file_digest(f, "sha256").hexdigest() == expected
    elif name != "stop":
        assert (directory / "commands.txt").read_text().splitlines() == wire
    if name.startswith("wdl"):
        assert all(s.candidates[0].latest_pair.info.wdl is not None for s in trace)
    assert wire[0] == "usi" and wire[-2:] == ["gameover draw", "quit"]
    return dict(backend=backend, name=name, pid=pid, commands=wire, moves=moves, timings=timings,
                startup_ms=startup, close_ms=elapsed, timer_max_ms=max(ticks), poll_max_ms=max(polls, default=None),
                private_delta=max(s["private_bytes"] for s in samples) - samples[0]["private_bytes"],
                rss_delta=max(s["rss_bytes"] for s in samples) - samples[0]["rss_bytes"],
                engine_private=started["private_bytes"], engine_rss=started["rss_bytes"],
                candidates=[len(s.candidates) for s in trace], recovered=True)


def main():
    output = Path(sys.argv[1]).resolve()
    output.mkdir(parents=True, exist_ok=len(sys.argv) > 2)
    if len(sys.argv) > 2:
        backend, name = sys.argv[2:4]
        if backend not in ("adapter", "python"):
            raise ValueError(backend)
        with TemporaryDirectory(dir=output) as temp:
            result = run(backend, name, Path(temp))
        with (output / "result.json").open("x", encoding="utf8") as f:
            json.dump(result, f, indent=2)
        return
    for index in range(3):
        for name in ("wdl", "wdl_flood", "stop", "nnue", "material"):
            results = []
            for backend in ("adapter", "python"):
                folder = output / f"{index}-{name}-{backend}"
                folder.mkdir()
                with (folder / "console.txt").open("x", encoding="utf8") as stream:
                    status = subprocess.run([sys.executable, "-B", __file__, str(folder), backend, name],
                                            stdout=stream, stderr=subprocess.STDOUT)
                print(folder.name, status.returncode, flush=True)
                if status.returncode == 0:
                    results.append(json.loads((folder / "result.json").read_text(encoding="utf8")))
            if len(results) == 2:
                assert results[0]["commands"] == results[1]["commands"], results


if __name__ == "__main__":
    main()
