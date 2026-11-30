"""Capture standalone USI transcripts and replayable 66-shogi histories."""

import argparse
import hashlib
import json
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Lock, Thread
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from source.core.position import Position
from source.engine.usi_parser import move_from_usi


class Engine:
    def __init__(self, executable, emit):
        self.emit = emit
        self.lines = Queue()
        self.process = subprocess.Popen(
            [str(executable)], cwd=executable.parent, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", bufsize=1,
        )
        self.readers = [
            Thread(target=self.read, args=(stream, tag), daemon=True)
            for stream, tag in ((self.process.stdout, "stdout"), (self.process.stderr, "stderr"))
        ]
        for reader in self.readers:
            reader.start()

    def read(self, stream, tag):
        for line in stream:
            line = line.rstrip()
            self.emit(tag, line=line)
            if tag == "stdout":
                self.lines.put(line)
        if tag == "stdout":
            self.lines.put(None)

    def send(self, command):
        self.emit("stdin", line=command)
        print(command, file=self.process.stdin, flush=True)

    def receive(self, prefix, timeout=10):
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0, deadline - time.monotonic()))
            except Empty as exc:
                raise TimeoutError(prefix) from exc
            if line is None:
                raise EOFError(prefix)
            if line == prefix or line.startswith(prefix + " "):
                return line

    def prepare(self):
        self.send("usi")
        self.receive("usiok")
        self.send("isready")
        self.receive("readyok", timeout=30)
        self.send("usinewgame")

    def search(self, moves):
        self.send("position startpos" + (" moves " + " ".join(moves) if moves else ""))
        self.send("go depth 1")
        return self.receive("bestmove").split()[1]

    def shutdown(self):
        killed = False
        try:
            if self.process.poll() is None:
                try:
                    self.send("quit")
                except OSError:
                    pass
            try:
                self.process.wait(3)
            except subprocess.TimeoutExpired:
                killed = True
                self.process.kill()
                self.process.wait(3)
        finally:
            for reader in self.readers:
                reader.join(1)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                try:
                    stream.close()
                except OSError:
                    # Windows can report the broken stdin pipe again on flush.
                    if stream is not self.process.stdin:
                        raise
        self.emit("exit", code=self.process.returncode,
                  exit_hex=f"{self.process.returncode & 0xffffffff:08x}", killed=killed)


def run(executable, target, build_history, replay_history=None):
    with target.open("w", encoding="utf-8") as output:
        output_lock = Lock()

        def emit(event, **data):
            with output_lock:
                print(json.dumps(dict(event=event, time_ns=time.perf_counter_ns(), **data)),
                      file=output, flush=True)

        with executable.open("rb") as binary:
            checksum = hashlib.file_digest(binary, "sha256").hexdigest()
        emit("configuration", executable=str(executable), working_directory=str(executable.parent),
             executable_sha256=checksum,
             eval_files=[str(file.relative_to(executable.parent))
                         for file in (executable.parent / "eval").glob("*")])

        def probe(name, action):
            emit("trial", name=name)
            engine = Engine(executable, emit)
            try:
                engine.prepare()
                action(engine)
            except (TimeoutError, EOFError, OSError, IndexError, ValueError) as exc:
                emit("failure", error=type(exc).__name__, message=str(exc))
            finally:
                engine.shutdown()

        probe("fresh_white", lambda engine: engine.search(["K*6f"]))
        probe("fresh_black", lambda engine: engine.search([]))
        probe("fresh_white_repeat", lambda engine: engine.search(["K*6f"]))
        probe("kings_placed", lambda engine: engine.search(["K*6f", "K*6a"]))
        battle = [f"{piece}*{file}{rank}"
                  for piece, file in zip("KGSNLR", "654321") for rank in "fa"]
        probe("fresh_battle", lambda engine: engine.search(battle))

        def inspect_startpos(engine):
            engine.send("position startpos")
            engine.send("d")
            engine.send("isready")
            engine.receive("readyok", timeout=30)

        probe("inspect_startpos", inspect_startpos)

        def reuse(engine):
            for moves in ([], ["K*6f"], ["K*6f", "K*6a", "G*5f"]):
                position = Position()
                for move in moves:
                    assert position.do_move(move_from_usi(move))
                answer = engine.search(moves)
                try:
                    legal = position.is_legal_move(move_from_usi(answer))
                except ValueError:
                    legal = False
                emit("legality", moves=moves, bestmove=answer, legal=legal)

        probe("reused_process", reuse)
        if replay_history:
            moves = json.loads(replay_history.read_text(encoding="utf-8"))
            probe("replay_history", lambda engine: engine.search(moves))
        if build_history is not None:
            moves = []

            def play(engine):
                position = Position()
                for _ in range(120):
                    answer = engine.search(moves)
                    legal = position.do_move(move_from_usi(answer))
                    emit("selfplay_move", move=answer, legal=legal)
                    if not legal:
                        return
                    moves.append(answer)
                    if position.is_game_over():
                        emit("selfplay_result", result=position.get_game_result())
                        return

            probe("build_history", play)
            build_history.write_text(json.dumps(moves, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--build-history", type=Path)
    parser.add_argument("--replay-history", type=Path)
    args = parser.parse_args()
    run(args.engine.resolve(strict=True), args.out, args.build_history, args.replay_history)
