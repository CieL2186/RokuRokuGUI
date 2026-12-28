"""Controllable USI child process for engine transport integration tests."""

import json
import os
from pathlib import Path
import random
import sys
import time


mode = sys.argv[1]
position = ""


def wait_for_release():
    deadline = time.monotonic() + 5
    while not Path(sys.argv[2]).exists() and time.monotonic() < deadline:
        time.sleep(0.005)


def gui_move():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from source.core.position import Position
    from source.engine.usi_parser import move_from_usi

    board = Position()
    moves = position.partition(" moves ")[2].split()
    for move in moves:
        if not board.do_move(move_from_usi(move)):
            raise ValueError(f"Illegal position history: {move}")
    if len(moves) < 12:
        piece = "KGSNLR"[len(moves) // 2]
        return f"{piece}*{'654321'[len(moves) // 2]}a"
    legal = board.get_all_legal_moves()
    captures = [move for move in legal if board.get_piece_at(move.to_square)]
    return random.Random(len(moves)).choice(captures or legal).to_usi() if legal else "resign"


for line in sys.stdin:
    command = line.strip()
    if command == "usi":
        if mode != "no_usi":
            print(f"id name test-engine-{os.getpid()}\nusiok", flush=True)
    elif command == "isready":
        if mode != "no_ready":
            if mode == "gated_ready":
                wait_for_release()
            print("readyok", flush=True)
    elif command == "usinewgame" and mode == "idle_exit":
        wait_for_release()
        os._exit(7)
    elif command.startswith("position "):
        position = command
    elif command.startswith("go "):
        print(f"info string searching {command} pid={os.getpid()}", flush=True)
        print("bestmove K*1f", file=sys.stderr, flush=True)
        if mode == "battle_first_move":
            print("bestmove 6e6d", flush=True)
            continue
        if mode in ("impasse_black", "impasse_white", "impasse_white_ignore_quit"):
            print("bestmove " + ("6b5b" if mode == "impasse_black" else "1e2e"), flush=True)
            continue
        if mode in ("no_search", "hold", "no_stop", "stop_reply_then_exit", "stop_resign", "gated_stop", "exit_on_stop"):
            continue
        if mode in ("resign", "resign_exit", "gated_resign_exit", "win", "out_of_board", "illegal"):
            if mode == "gated_resign_exit":
                wait_for_release()
            reply = {"win": "win", "out_of_board": "1g1f", "illegal": "P*1f"}.get(mode, "resign")
            print(f"bestmove {reply}", flush=True)
            if mode in ("resign_exit", "gated_resign_exit"):
                os._exit(7)
            continue
        if mode in ("gated_move", "gated_exit"):
            wait_for_release()
        if mode in ("crash", "gated_exit"):
            os._exit(7)
        if mode == "invalid":
            print("bestmove invalid", flush=True)
            continue
        moves = position.partition(" moves ")[2].split()
        if mode in ("repetition", "repetition_ignore_quit", "perpetual_check"):
            if mode != "perpetual_check":
                filename, prefix = "nnue-mate-history.json", 16
                cycle = ("3e2d", "1a2a", "2d3e", "2a1a")
            else:
                filename, prefix = "history.json", 105
                cycle = ("4f5f", "5e4e", "5f4f", "4e5e")
            record = Path(__file__).resolve().parents[2] / "stage4-results" / filename
            recorded = json.loads(record.read_text(encoding="utf-8"))
            reply = recorded[len(moves)] if len(moves) < prefix else cycle[(len(moves) - prefix) % 4]
            print(f"bestmove {reply}", flush=True)
            continue
        if mode == "resign_after_two" and len(moves) >= 2:
            print("bestmove resign", flush=True)
            continue
        next_move = ("K*6f", "K*6a", "G*5f", "G*5a", "S*4f", "S*4a")
        print("info depth 1\r\nbest", end="", flush=True)
        time.sleep(0.015)
        move = gui_move() if mode == "gui" else next_move[len(moves) % len(next_move)]
        print(f"move {move}\r", flush=True)
        if mode == "move_then_exit":
            break
    elif command == "stop":
        if mode == "exit_on_stop":
            os._exit(7)
        if mode == "gated_stop":
            wait_for_release()
            print("bestmove K*1f", flush=True)
            mode = "normal"
        if mode == "stop_resign":
            print("bestmove resign", flush=True)
        if mode in ("hold", "no_search", "stop_reply_then_exit"):
            time.sleep(0.015)
            print("bestmove K*1f", flush=True)
            if mode == "stop_reply_then_exit":
                break
            mode = "normal"
    elif command == "quit" and not mode.endswith("ignore_quit"):
        break
if mode == "ignore_quit":
    time.sleep(10)
