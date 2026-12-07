"""Probe a single real engine and validate one move from a known position."""

import argparse
import hashlib
import json
import time
from pathlib import Path

from stage4_usi import Engine, Position, move_from_usi


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", type=Path)
    parser.add_argument("log", type=Path)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--plies", type=int, default=13)
    parser.add_argument("--eval", type=Path)
    args = parser.parse_args()
    moves = json.loads(args.history.read_text(encoding="utf-8"))[:args.plies] if args.history else []
    position = Position()
    for command in moves:
        move = move_from_usi(command)
        assert position.is_legal_move(move), command
        assert position.do_move(move), command

    with args.log.open("w", encoding="utf-8") as stream:
        def emit(event, **fields):
            print(json.dumps(dict(event=event, ns=time.perf_counter_ns(), **fields)),
                  file=stream, flush=True)

        emit("engine", file=args.engine.name, sha256=hashlib.sha256(args.engine.read_bytes()).hexdigest(),
             eval_sha256=hashlib.sha256(args.eval.read_bytes()).hexdigest() if args.eval else None)
        engine = Engine(args.engine.resolve(), emit)
        try:
            engine.prepare()
            text = engine.search(moves)
            try:
                legal = position.is_legal_move(move_from_usi(text))
            except ValueError as exc:
                emit("legal", move=text, legal=False, reason=str(exc))
                raise
            emit("legal", move=text, legal=legal)
            assert legal, text
        finally:
            engine.shutdown()
        assert engine.process.returncode == 0, engine.process.returncode


if __name__ == "__main__":
    main()
