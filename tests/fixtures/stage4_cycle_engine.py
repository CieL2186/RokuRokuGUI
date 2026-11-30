"""Return moves from a verified, reversible four-ply cycle."""

import sys

seed_plies = int(sys.argv[1])
cycle = sys.argv[2:]
ply = 0
for line in sys.stdin:
    command = line.strip()
    if command == "usi":
        print("id name stage4-cycle\nusiok", flush=True)
    elif command == "isready":
        print("readyok", flush=True)
    elif command.startswith("position "):
        ply = len(command.partition(" moves ")[2].split())
    elif command.startswith("go "):
        print("bestmove " + cycle[(ply - seed_plies) % len(cycle)], flush=True)
    elif command == "quit":
        break
