"""Replay legal 66 shogi moves with deterministic USI search observations."""

import json
import os
from pathlib import Path
import sys
from time import monotonic, sleep


ROOT = Path(__file__).resolve().parents[2]
MOVES = json.loads((ROOT / "stage4-results" / "nnue-mate-history.json").read_text(encoding="utf-8"))
MODE = sys.argv[1]
GATE = Path(sys.argv[2]) if len(sys.argv) > 2 else None
LOG = Path(sys.argv[3]) if len(sys.argv) > 3 else None
ply = 0
searches = 0


def wait_for_gate() -> None:
    deadline = monotonic() + 6
    while not GATE.exists() and monotonic() < deadline:
        sleep(0.003)


for line in sys.stdin:
    command = line.strip()
    if LOG is not None:
        with LOG.open("a", encoding="utf-8") as stream:
            stream.write(command + "\n")
    if command == "usi":
        if MODE.startswith("wdl"):
            print("option name RokuRokuShowWDL type check default false")
        print(f"id name SearchInfo {MODE}\nusiok", flush=True)
    elif command == "isready":
        print("readyok", flush=True)
    elif command.startswith("position "):
        ply = len(command.partition(" moves ")[2].split())
    elif command.startswith("go "):
        searches += 1
        move = MOVES[ply] if ply < len(MOVES) else "resign"
        phase = "placement" if ply < 12 else "match"
        wdl = f"rrwdl v1 calibrated.1 {phase} 650 120 230 " if MODE.startswith("wdl") else ""
        if MODE == "wdl_display":
            win = 470 + 60 * (ply % 5)
            model = "fixture-demo.1" if ply < 20 else "fixture-demo.2"
            wdl = f"rrwdl v1 {model} {phase} {win} 100 {900 - win} "
            if ply in (4, 15):
                wdl = ""
            elif ply in (41, 42):
                values = "1000 0 0" if ply == 41 else "0 0 1000"
                wdl = f"rrwdl v1 decisive-v1 match {values} "
        if MODE in ("pause", "wdl_pause"):
            if searches == 1:
                print(f"info depth 2 score cp 111 {wdl}pv {move}", flush=True)
                continue
            wait_for_gate()
            wdl = ""
        if MODE == "crash":
            print(f"info depth 5 score cp 51 pv {move}", flush=True)
            wait_for_gate()
            os._exit(7)
        if MODE == "gated":
            print(f"info depth 3 score cp 80 pv {move}", flush=True)
            wait_for_gate()
        if MODE in ("flood", "wdl_flood"):
            rows = [f"info depth 8 score cp {index} multipv {1 + index % 8} nodes {index} {wdl}pv {move}"
                    for index in range(8_000)]
            sys.stdout.write("\n".join(rows) + "\n")
        if MODE == "wdl_flood":
            print("info depth 99 score cp 999 rrwdl v1 " + "x" * (16 * 1024) + " placement 600 0 400 pv " + move)
            print("info depth 99 score cp 999 rrwdl v1 " + "x" * (256 * 1024) + " placement 600 0 400 pv " + move)
        if MODE == "partial":
            if ply == 0:
                print(f"info depth 1 pv {move}")
            elif ply == 1:
                print("info depth 4 score cp 45")
            else:
                print(f"info depth 7 score cp broken pv {move}")
            print("info nodes 112 nps 2000 time 56")
        elif MODE == "mismatch":
            print("info depth 4 score cp 101 pv K*1f")
        else:
            score = ("mate 3" if ply == 41 else "mate -2" if ply == 42
                     else f"cp {222 if MODE in ('pause', 'wdl_pause') else 120 + ply}")
            bound = " lowerbound" if ply == 1 else ""
            print(f"info depth 6 seldepth 7 score {score}{bound} multipv 1 nodes 250 time 3 {wdl}pv {move}")
            print(f"info depth 5 score cp -333 multipv 2 pv {move}")
        print(f"bestmove {move}", flush=True)
    elif command == "stop":
        wdl = "rrwdl v1 old-notification placement 900 0 100 " if MODE == "wdl_pause" else ""
        print(f"info depth 99 score cp 999 {wdl}pv B*6f\nbestmove K*6f", flush=True)
    elif command == "quit":
        break
