"""USI subprocess with observable handshake, stop and failure behavior."""

import json
from pathlib import Path
import sys
from threading import Thread
from time import monotonic, sleep


log, gate = map(Path, sys.argv[1:3])
mode, option = sys.argv[3:5]
history = json.loads((Path(__file__).resolve().parents[2] / "stage4-results/history.json").read_text())
ply = 0
searches = 0


def wait_for_gate():
    deadline = monotonic() + 5
    while not gate.exists() and monotonic() < deadline:
        sleep(0.003)


def finish_at_gate(move):
    wait_for_gate()
    print(f"bestmove {move}", flush=True)


for line in sys.stdin:
    command = line.strip()
    with log.open("a", encoding="utf-8") as stream:
        stream.write(command + "\n")
    if command == "usi":
        print("id name Analysis fixture")
        if option != "absent":
            print(f"option {option}")
        print("usiok", flush=True)
    elif command == "isready" and mode != "hold_ready":
        print("readyok", flush=True)
    elif command.startswith("position "):
        ply = len(command.partition(" moves ")[2].split())
    elif command.startswith("go "):
        searches += 1
        move = history[ply]
        if mode == "crash":
            sys.exit(7)
        print(f"info depth 4 seldepth 6 multipv 1 score cp {100 + ply} nodes 90 time 3 pv {move}")
        print(f"info depth 3 multipv 2 score cp 10 pv {move}")
        print(f"info depth 2 multipv 3 score cp 5 pv {move}")
        print(f"info depth 1 multipv 8 score cp 3 pv {move}", flush=True)
        if mode == "race" and searches == 1:
            Thread(target=finish_at_gate, args=(move,), daemon=True).start()
        elif command != "go infinite":
            reply = {"win": "win", "resign": "resign", "illegal": "1a1b", "outside": "1g1f",
                     "malformed": "", "invalid_pv": move}.get(mode, move)
            if mode == "invalid_pv":
                print("info depth 31 multipv 1 score cp 999 pv 1a1b")
            print(f"bestmove {reply}", flush=True)
    elif command == "stop":
        if mode == "crash_stop":
            sys.exit(8)
        if mode == "ignore_stop":
            continue
        if mode == "delay_stop":
            wait_for_gate()
        print(f"info depth 99 score cp 999 pv {history[ply]}\nbestmove {history[ply]}", flush=True)
    elif command == "quit" and mode != "ignore_stop":
        break
