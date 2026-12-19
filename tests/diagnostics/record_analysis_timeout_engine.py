"""Return one legal result, then stall after the second go and ignore quit."""

from pathlib import Path
import sys
from time import sleep


trace = Path(sys.argv[1])
searches = 0
for line in sys.stdin:
    command = line.strip()
    with trace.open("a", encoding="utf-8") as output:
        output.write(command + "\n")
    if command == "usi":
        print(f"id name Stage Five Timeout\noption name EvalFile type string default {Path(__file__).resolve()}\nusiok", flush=True)
    elif command == "isready":
        print("readyok", flush=True)
    elif command.startswith("go "):
        searches += 1
        if searches == 1:
            print("info depth 1 score cp 1 pv R*6a\nbestmove R*6a", flush=True)
    elif command == "quit":
        sleep(20)
