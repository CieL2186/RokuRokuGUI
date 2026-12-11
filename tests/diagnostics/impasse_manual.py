"""Open an interactive mutual-entry or impasse checkpoint."""

import argparse
import sys

from mate_manual import QApplication, MainWindow, Position


def open_scenario(window, scenario):
    position = Position()
    position.board = position.create_empty_board()
    position.phase = "対局"
    position.board.update({"6b": "K", "1e": "k"})
    pawns = {"black-win": 8, "white-win": 4}.get(scenario, 6)
    position.hands = {
        "black": {"R": 1, "P": pawns, "G": 1, "S": 1, "N": 1, "L": 1},
        "white": {"B": 1, "P": 12 - pawns, "G": 1, "S": 1, "N": 1, "L": 1},
    }
    if scenario == "invalid":
        position.hands["black"].update(P=7, G=0)
    elif scenario == "hold":
        position.board.update({"6b": None, "1b": "K", "6d": "R", "5d": "b"})
        del position.hands["black"]["R"]
        del position.hands["white"]["B"]

    window.controller._request_new_game({
        "time_mode": "none",
        "mutual_entry_enabled": True,
        "mutual_entry_plies": 1,
        "impasse_scoring_enabled": scenario != "draw",
    }, position)
    window.setWindowTitle(f"66将棋GUI 第5段階の手動確認 — {scenario}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("draw", "hold", "black-win", "white-win", "point-draw", "invalid"))
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    window = MainWindow()
    window.show()
    open_scenario(window, args.scenario)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
