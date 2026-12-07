"""Open a repetition position one move before adjudication."""

import argparse
import json
import sys

from mate_manual import QApplication, MainWindow, Position, ROOT, replay_move


def open_scenario(window, scenario):
    controller = window.controller
    controller.new_game_from_settings({"time_mode": "none"})
    if scenario == "draw":
        record = ROOT / "stage4-results/nnue-mate-history.json"
        prefix = json.loads(record.read_text(encoding="utf-8"))[:16]
        cycle = "3e2d 1a2a 2d3e 2a1a".split()
    else:
        position = Position()
        position.board = position.create_empty_board() | {"6f": "K", "1a": "k", "2b": "R"}
        position.hands = {"black": {}, "white": {}}
        position.phase = "対局"
        controller.new_game(position)
        prefix = []
        cycle = "2b1b 1a2a 1b2b 2a1a".split()
    for text in prefix + (cycle * 3)[:-1]:
        replay_move(window, text)
    if controller.match_controller.is_ended():
        raise RuntimeError("The checkpoint ended before the final move.")
    window.setWindowTitle(f"66将棋GUI 第4段階の手動確認 — {scenario} — 後手 2a1a")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("draw", "perpetual"))
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    window = MainWindow()
    window.show()
    open_scenario(window, args.scenario)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
