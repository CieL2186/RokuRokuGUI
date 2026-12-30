"""Send a bounded burst of long USI info rows for the Stage 5 stress check."""

from pathlib import Path
import sys
from time import sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from source.core.position import Position
from source.engine.usi_parser import move_from_usi


mode = sys.argv[1]
variant = sys.argv[2] if len(sys.argv) > 2 else "original"
if variant not in ("original", "shared", "distinct"):
    raise ValueError(variant)
long_pv = " ".join(("6e5d", "5a4b", "5d6e", "4b5a") * 70)
cycles = (
    ("6e5d", "5a4b", "5d6e", "4b5a"),
    ("6e5d", "4a4b", "5d6e", "4b4a"),
    ("6e5d", "3a4b", "5d6e", "4b3a"),
    ("6e5f", "5a4b", "5f6e", "4b5a"),
    ("6e5f", "4a4b", "5f6e", "4b4a"),
    ("6e5f", "3a4b", "5f6e", "4b3a"),
    ("4f5f", "5a4b", "5f4f", "4b5a"),
    ("4f5f", "4a4b", "5f4f", "4b4a"),
)
pvs = [" ".join(cycle * 70) for cycle in cycles] if variant == "distinct" else [long_pv] * 8
rank_moves = ()
for line in sys.stdin:
    command = line.strip()
    if command == "usi":
        print("id name 66 Analysis Flood\noption name MultiPV type spin default 1 min 1 max 8\nusiok", flush=True)
    elif command == "isready":
        print("readyok", flush=True)
    elif command.startswith("position "):
        position = Position()
        for token in command.partition(" moves ")[2].split():
            assert position.do_move(move_from_usi(token))
        rank_moves = ("6e5d", *[move.to_usi() for move in position.iter_legal_moves() if move.to_usi() != "6e5d"][:7])
        assert len(rank_moves) == 8 and position.is_legal_move(move_from_usi(rank_moves[0]))
        if variant == "distinct":
            for cycle in cycles:
                key = position.repetition_key()
                for token in cycle:
                    assert position.do_move(move_from_usi(token))
                assert key == position.repetition_key()
                for _ in cycle:
                    assert position.undo_move()
    elif command.startswith("go "):
        for burst in range(40):
            rows = []
            for index in range(200):
                rank = 1 + index % 8
                nodes = 1 + burst * 200 + index
                if mode == "mixed" and index % 13 == 0:
                    rows.append(f"info depth 20 multipv {rank} nodes {nodes}")
                else:
                    rows.append(f"info depth 20 score cp {nodes} multipv {rank} nodes {nodes} nps 100000 "
                                f"time {burst * 20} pv {pvs[rank - 1]}")
            print("\n".join(rows), flush=True)
            sleep(0.02)
        for rank, move in enumerate(rank_moves, 1):
            print(f"info depth 23 score cp {rank} multipv {rank} nodes 8000 nps 100000 time 800 "
                  f"pv {pvs[rank - 1] if variant != "original" or rank == 1 else move}")
        for rank, move in enumerate(rank_moves, 1):
            print(f"info depth 29 multipv {rank} pv {pvs[rank - 1] if variant != "original" or rank == 1 else move}")
            print(f"info depth 32 score cp {400 + rank - 1} multipv {rank}")
        print(f"info depth 99 score cp 999 multipv 1 pv {long_pv * 15}")
        print("info string " + "x" * (256 * 1024))
        print("info depth 99 score cp 999 multipv 9 nodes 100000 pv " + rank_moves[0])
        print(f"bestmove {rank_moves[0]}", flush=True)
    elif command == "quit":
        break
