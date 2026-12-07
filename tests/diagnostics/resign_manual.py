"""Open interactive stage 3 scenarios in the Windows GUI."""

import argparse
import sys
from unittest.mock import patch

from mate_manual import QApplication, MainWindow, Position, ROOT, replay_move

from source.engine.ai_worker import AIWorker


def mock_worker(side, **kwargs):
    fixture = ROOT / "tests/fixtures/usi_engine.py"
    return AIWorker(side, **kwargs, arguments=("-u", str(fixture), "resign_after_two"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("human", "ai", "no-move"))
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    window = MainWindow()
    window.setWindowTitle(f"66将棋GUI 第3段階の手動確認 — {args.scenario}")
    window.show()
    controller = window.controller
    settings = {"time_mode": "none"}
    if args.scenario == "ai":
        settings.update(black_player="AI", black_engine_path=sys._base_executable)
        with patch("source.controller.game_controller.AIWorker", mock_worker):
            controller.new_game_from_settings(settings)
            return app.exec()

    controller.new_game_from_settings(settings)
    if args.scenario == "human":
        replay_move(window, "K*6f")
        replay_move(window, "K*6a")
    else:
        position = Position()
        position.board = position.create_empty_board() | {"1a": "k", "6f": "K", "2c": "G", "3b": "B"}
        position.hands = {"black": {}, "white": {}}
        position.phase = "対局"
        position.side_to_move = "white"
        controller.new_game(position)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
