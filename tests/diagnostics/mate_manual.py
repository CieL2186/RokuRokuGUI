"""Open one stage 2 checkpoint for interactive testing on the desktop."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication

from source.core.position import Position
from source.engine.usi_parser import move_from_usi
from source.gui.main_window import MainWindow


SCENARIOS = {
    "escape48": "48手目まで — 先手 L*1e",
    "mate43": "43手目まで — 後手 3d3e+",
    "pawn-mate": "打ち歩詰め — 先手 P*1b は拒否",
    "pawn-escape": "合法な歩打ち — 先手 P*1b",
}


def replay_move(window, text):
    """Use the same board and hand signals as the stage 5 GUI diagnostic."""
    match = window.controller.match_controller
    move = move_from_usi(text)
    side = match.current_side()
    before = len(match.position.get_move_history())
    if move.is_drop:
        stand = window.black_hand_stand if side == "black" else window.white_hand_stand
        stand.hand_piece_clicked.emit(side, move.drop_piece)
    else:
        window.board_widget.square_clicked.emit(move.from_square)
    window.board_widget.square_clicked.emit(move.to_square)
    if match.current_player()._pending_promotion_moves:
        button = window.promote_button if move.promote else window.no_promote_button
        button.click()
    history = match.position.get_move_history()
    if len(history) != before + 1 or history[-1] != move:
        raise RuntimeError(f"GUI replay failed at ply {before + 1}: {text}")


def open_scenario(window, scenario):
    controller = window.controller
    controller.new_game_from_settings({
        "black_player": "Human",
        "white_player": "Human",
        "time_mode": "none",
    })
    if scenario == "escape48":
        record = ROOT / "docs/探索設定-第5段階の検証.md"
        moves = record.read_text(encoding="utf-8").split("```text\n", 1)[1].split("```", 1)[0].split()
        if len(moves) != 48 or moves[-1] != "L*1d":
            raise ValueError("The 48-ply record has changed.")
        for text in moves:
            replay_move(window, text)
    elif scenario == "mate43":
        record = ROOT / "stage4-results/nnue-mate-history.json"
        moves = json.loads(record.read_text(encoding="utf-8"))
        if len(moves) != 44 or moves[-1] != "3d3e+":
            raise ValueError("The 44-ply record has changed.")
        for text in moves[:-1]:
            replay_move(window, text)
    else:
        # Same artificial positions as PawnDropMateTest.
        position = Position()
        position.board = position.create_empty_board() | {"6f": "K", "1a": "k", "2c": "G"}
        if scenario == "pawn-mate":
            position.board["3b"] = "B"
        position.hands = {"black": {"P": 1}, "white": {}}
        position.phase = "対局"
        controller.new_game(position)

    if controller.match_controller.is_ended():
        raise RuntimeError(f"The checkpoint is already over: {scenario}")
    window.setWindowTitle(f"66将棋GUI 手動確認 — {SCENARIOS[scenario]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=SCENARIOS)
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    window = MainWindow()
    window.show()
    open_scenario(window, args.scenario)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
