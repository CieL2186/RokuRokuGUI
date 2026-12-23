"""Deterministic candidates for the analysis GUI's normal USI path."""

import json
from pathlib import Path
import re
import sys
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from source.core.position import Position
from source.engine.search_info import SearchPosition
from source.engine.usi_parser import move_from_usi


log, gate = map(Path, sys.argv[1:3])
mode = sys.argv[3]
history = json.loads((ROOT / "stage4-results/history.json").read_text(encoding="utf-8"))
cycle = "6e5d 5a4b 5d6e 4b5a".split()


def parse_position(command):
    origin, _, moves_text = command.partition(" moves ")
    moves = moves_text.split()
    if origin == "position startpos":
        position = Position(keep_undo=False)
    else:
        ranks, turn, hand, _ = origin.removeprefix("position sfen ").split()
        board = Position.create_empty_board()
        for rank, layout in zip("abcdef", ranks.split("/"), strict=True):
            file = 6
            for token in re.findall(r"[1-6]|\+?[A-Za-z]", layout):
                if token.isdigit():
                    file -= int(token)
                else:
                    board[f"{file}{rank}"] = token
                    file -= 1
        hands = {"black": {}, "white": {}}
        for count, piece in re.findall(r"(\d*)([A-Za-z])", hand):
            hands["black" if piece.isupper() else "white"][piece.upper()] = int(count or "1")
        position = Position.from_battle_state(board, hands, "black" if turn == "b" else "white", keep_undo=False)
    for token in moves:
        assert position.do_move(move_from_usi(token)), command
    return position, moves


def line_from(position, first):
    trial = SearchPosition.capture(position).to_position()
    assert trial.do_move(first)
    line = [first.to_usi()]
    for _ in range(5):
        choices = sorted(trial.iter_legal_moves(), key=lambda move: move.to_usi())
        if not choices:
            break
        move = choices[0]
        trial.do_move(move)
        line.append(move.to_usi())
    return line


position = Position(keep_undo=False)
moves = []
pending_bestmove = None
count = 1

for entry in sys.stdin:
    command = entry.strip()
    with log.open("a", encoding="utf-8") as file:
        file.write(command + "\n")
    if command == "usi":
        print("id name 66 GUI Test USI")
        if mode != "single":
            print("option name MultiPV type spin default 1 min 1 max 8")
        if mode == "wdl_long":
            print("option name RokuRokuShowWDL type check default false")
        print("usiok", flush=True)
    elif command.startswith("setoption name MultiPV value "):
        count = int(command.split()[-1])
    elif command == "isready":
        print("readyok", flush=True)
    elif command.startswith("position "):
        position, moves = parse_position(command)
    elif command.startswith("go "):
        assert pending_bestmove is None, "go received before the previous search finished"
        if mode == "crash":
            sys.exit(7)
        choices = sorted(position.iter_legal_moves(), key=lambda move: move.to_usi())
        if moves == history[:len(moves)] and len(moves) < len(history):
            preferred = move_from_usi(history[len(moves)])
            if preferred in choices:
                choices.remove(preferred)
                choices.insert(0, preferred)
        best = choices[0].to_usi() if choices else "resign"
        for rank, move in enumerate(choices[:count], 1):
            pv = line_from(position, move)
            if mode in ("long", "wdl_long") and rank == 1 and moves == history[:16]:
                pv = cycle * 70
            elif mode == "bad_tail" and rank == 1:
                pv = pv[:2] + ["9a9b"]
            score = ("cp 120 lowerbound", "cp -30 upperbound", "mate -3")[min(rank, 3) - 1]
            stats = f"depth {16 - rank} seldepth 24 multipv {rank} nodes 20100 nps 100500 time 200"
            if mode == "wdl_long":
                phase = "placement" if position.phase == "配置" else "match"
                if rank == 1:
                    print(f"info {stats} score cp 403 pv {move.to_usi()}")
                    print(f"info {stats} rrwdl v1 fixture-demo.1 {phase} 640 120 240 pv {' '.join(pv)}")
                    continue
                if rank == 3:
                    print(f"info {stats} score {score} rrwdl v1 decisive-v1 {phase} 0 0 1000 pv {' '.join(pv)}")
                    continue
            if mode == "partial" and rank == 2:
                print(f"info {stats} score cp 777")
                print(f"info {stats} pv {' '.join(pv)}")
            else:
                print(f"info {stats} score {score} pv {' '.join(pv)}")
        if mode == "partial" and len(choices) > 1:
            print(f"info depth 22 multipv 1 pv {' '.join(line_from(position, choices[1]))}")
        if command == "go infinite":
            pending_bestmove = best
            sys.stdout.flush()
        else:
            print(f"bestmove {best}", flush=True)
    elif command == "stop":
        if pending_bestmove is None:
            continue
        if mode == "slow_stop":
            deadline = monotonic() + 3
            while not gate.exists() and monotonic() < deadline:
                sleep(0.004)
        best, pending_bestmove = pending_bestmove, None
        print(f"info depth 99 score cp 999 pv {best}\nbestmove {best}", flush=True)
    elif command == "quit":
        break
