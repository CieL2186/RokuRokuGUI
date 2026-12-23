"""USI subprocess with observable handshake, stop and failure behavior."""

import json
from pathlib import Path
import sys
from threading import Thread
from time import monotonic, sleep


log, gate = map(Path, sys.argv[1:3])
mode, option = sys.argv[3:5]
evaluation = Path(sys.argv[5]).resolve() if len(sys.argv) > 5 else Path(__file__).resolve()
history = json.loads((Path(__file__).resolve().parents[2] / "stage4-results/history.json").read_text())
ply = 0
searches = 0
wdl_option = "option name RokuRokuShowWDL type check default "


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
        if mode == "record_profile_change" and gate.exists():
            print("id name Changed analysis fixture")
        else:
            print("id name Analysis fixture")
        if option != "absent":
            print(f"option {option}")
        if mode.startswith("wdl") and mode != "wdl_unsolicited":
            print(wdl_option + ("true" if mode == "wdl_wrong_default" else "false"))
            if mode == "wdl_duplicate":
                print(wdl_option + "false")
        print(f"option name EvalFile type string default {evaluation}")
        print("usiok", flush=True)
    elif command == "isready" and mode != "hold_ready":
        print("readyok", flush=True)
    elif command.startswith("position "):
        ply = len(command.partition(" moves ")[2].split())
        if command.startswith("position sfen "):
            ply += int(command.partition(" moves ")[0].split()[-1]) - 1
    elif command.startswith("go "):
        searches += 1
        move = history[ply]
        if mode == "record_crash_once" and ply == 12 and not gate.exists():
            gate.touch()
            sys.exit(7)
        if mode == "crash":
            sys.exit(7)
        if mode == "record_no_score":
            print(f"info depth 4 pv {move}\nbestmove {move}", flush=True)
            continue
        if mode == "wdl_record" and ply == 15 and not gate.exists():
            gate.touch()
            sys.exit(7)
        if mode == "record_graph":
            values = (40, -210, 440, -270, -125, 450, 660, 400, -840, -360, 255)
            score = {11: "cp 720 upperbound", 12: "cp 6200", 14: "cp -650",
                     15: None, 16: "mate +3", 17: "mate +5 lowerbound"}.get(ply, f"cp {values[ply % len(values)]}")
            score_field = f"score {score} " if score is not None else ""
            print(f"info depth 16 {score_field}nodes 4567 time 180 pv {move}")
            if ply == 12:
                print("info depth 13 multipv 2 score cp 230 pv 5e5d")
            reply = "5e5d" if ply == 12 else move
            print(f"bestmove {reply}", flush=True)
            continue
        if mode.startswith("wdl"):
            phase = "placement" if ply < 12 else "match"
            wdl = f"rrwdl v1 calibrated.1 {phase} 650 120 230 " if mode != "wdl_stop" or searches == 1 else ""
            if mode in ("wdl_record", "wdl_archive"):
                win = 520 + 60 * (ply % 4)
                wdl = f"rrwdl v1 fixture-demo.1 {phase} {win} 100 {900 - win} "
                if (mode == "wdl_record" and ply == 13) or (mode == "wdl_archive" and ply == 15):
                    wdl = ""
                elif ply == 14:
                    print(f"info depth 4 score mate +3 rrwdl v1 decisive-v1 match 1000 0 0 pv {move}")
                    print(f"bestmove {move}", flush=True)
                    continue
            print(f"info depth 4 seldepth 6 score cp {100 + ply} multipv 1 nodes 90 time 3 {wdl}pv {move}")
            if mode == "wdl_illegal_pv":
                print(f"info depth 31 seldepth 6 score cp 999 multipv 1 nodes 90 time 3 {wdl}pv 1a1b")
        else:
            print(f"info depth 4 seldepth 6 multipv 1 score cp {100 + ply} nodes 90 time 3 pv {move}")
        second_wdl = (f"rrwdl v1 fixture-candidate.1 {phase} 0 1000 0 "
                      if mode == "wdl_archive" and ply == 12 else "")
        print(f"info depth 3 multipv 2 score cp 10 {second_wdl}pv {move}")
        print(f"info depth 2 multipv 3 score cp 5 pv {move}")
        print(f"info depth 1 multipv 8 score cp 3 pv {move}", flush=True)
        if mode in ("record_stop_at_boundary", "record_profile_change") and ply == 12 and not gate.exists():
            continue
        if mode == "wdl_archive" and ply == 13 and not gate.exists():
            continue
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
        if mode == "wdl_archive":
            gate.touch()
        wdl = ""
        if mode == "wdl_stop":
            phase = "placement" if ply < 12 else "match"
            wdl = f"rrwdl v1 old-notification {phase} 900 0 100 "
        print(f"info depth 99 score cp 999 {wdl}pv {history[ply]}\nbestmove {history[ply]}", flush=True)
    elif command == "quit" and mode != "ignore_stop":
        break
