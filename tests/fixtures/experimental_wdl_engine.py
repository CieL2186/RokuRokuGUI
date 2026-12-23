"""Deterministic USI engine for verification of the opt-in placement experiment."""

import json
import os
from pathlib import Path
import sys


HERE = Path(__file__).resolve()
IDENTITY = {"name": "M5500k PlacementMoveOrder Mock", "author": "GUI tests", "version": "1"}
MODEL_ID = "exp-m5500k-selfplay-12k-pv1-placement-r1"
SHOW = "setoption name RokuRokuShowWDL value true"
ALLOW = "setoption name RokuRokuAllowExperimentalWDL value true"


def options(supported=True):
    declarations = ["name RokuRokuShowWDL type check default false", "name MultiPV type spin default 1 min 1 max 8",
                    "name PlacementMoveOrder type check default true", f"name EvalFile type string default {HERE}"]
    if supported:
        declarations.append("name RokuRokuAllowExperimentalWDL type check default false")
    return declarations


def main():
    log = Path(sys.argv[1])
    log = log.with_name(f"{log.stem}-{os.getpid()}{log.suffix}")
    supported = sys.argv[2] != "unsupported"
    history = json.loads((HERE.parents[2] / "stage4-results" / "nnue-mate-history.json").read_text(encoding="utf-8"))
    show = allow = False
    ply = 0
    for line in sys.stdin:
        command = line.strip()
        with log.open("a", encoding="utf-8") as stream:
            stream.write(command + "\n")
        if command == "usi":
            for field, value in IDENTITY.items():
                print(f"id {field} {value}")
            for option in options(supported):
                print(f"option {option}")
            print("usiok", flush=True)
        elif command == SHOW:
            show = True
        elif command == ALLOW:
            allow = supported
        elif command == "isready":
            print("readyok", flush=True)
        elif command.startswith("position "):
            ply = len(command.partition(" moves ")[2].split())
        elif command.startswith("go "):
            move = history[ply] if ply < len(history) else "resign"
            phase = "placement" if ply < 12 else "match"
            # The unsolicited scenario exercises the receiver's independent guard.
            trial = allow or sys.argv[2] == "unsolicited"
            win = 530 + 30 * (ply % 4)
            wdl = f"rrwdl v1 {MODEL_ID} {phase} {win} 100 {900 - win} " if show and trial else ""
            print(f"info depth 8 score cp {100 + ply} multipv 1 nodes 12000 {wdl}pv {move}")
            print(f"bestmove {move}", flush=True)
        elif command == "quit":
            break


if __name__ == "__main__":
    main()
