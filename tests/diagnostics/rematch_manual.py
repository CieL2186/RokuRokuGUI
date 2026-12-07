"""Open a stage 6 scenario in the desktop GUI."""

import argparse
import sys
from unittest.mock import patch

from mate_manual import QApplication, MainWindow, Position, ROOT, replay_move

from PySide6.QtCore import QTimer
from source.controller.end_settings import Adjudication
from source.engine.search_limits import SearchMode, SearchSettings
from source.engine.ai_worker import AIWorker, EngineTimeouts


def open_scenario(window, scenario):
    controller = window.controller
    if scenario == "settings":
        QTimer.singleShot(0, window.match_action.trigger)
        return
    if scenario == "auto":
        controller.new_game_from_settings({
            "black_player": "AI", "white_player": "AI",
            "black_engine_path": sys._base_executable, "white_engine_path": sys._base_executable,
            "time_mode": "none", "repetition_adjudication": Adjudication.RESTART,
            "automatic_restart": True, "restart_limit": 1,
        })
        return

    position = Position()
    position.board = position.create_empty_board()
    position.phase = "対局"
    position.board.update({"6b": "K", "1e": "k"})
    position.hands = {
        "black": {"R": 1, "P": 8, "G": 1, "S": 1, "N": 1, "L": 1},
        "white": {"B": 1, "P": 4, "G": 1, "S": 1, "N": 1, "L": 1},
    }
    settings = {
        "time_mode": "none", "mutual_entry_enabled": True, "mutual_entry_plies": 1,
        "mutual_entry_adjudication": Adjudication.RESTART,
    }
    if scenario == "score":
        position.board.update({"6b": None, "6f": "K"})
        settings.update(mutual_entry_enabled=False, impasse_scoring_enabled=True,
                        repetition_adjudication=Adjudication.IMPASSE)
    if scenario in ("swap", "pending"):
        settings.update(white_player="AI", white_engine_path=sys._base_executable)
    if scenario == "pending":
        position.board.update({"6b": None, "5b": "K"})
        settings.update(automatic_restart=True, mutual_entry_plies=3)
    if scenario == "swap":
        settings.update(
            mutual_entry_adjudication=Adjudication.SWAP, time_mode="byoyomi",
            black_name="A", white_name="B", black_main_time_min=2, white_main_time_min=5,
            black_byoyomi_sec=10, white_byoyomi_sec=20,
            white_search_settings=SearchSettings(SearchMode.NODES, 12000),
        )
        begin_new_game = controller._begin_new_game

        def report_settings(next_settings, *args, **kwargs):
            begin_new_game(next_settings, *args, **kwargs)
            for side in ("black", "white"):
                details = {key: value for key, value in next_settings.items() if key.startswith(side + "_")}
                print(side, details, flush=True)

        controller._begin_new_game = report_settings
    controller._request_new_game(settings, position)
    if scenario == "score":
        cycle = ["6f5f", "1e2e", "5f6f", "2e1e"]
        for move in cycle * 2 + cycle[:3]:
            replay_move(window, move)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("settings", "same", "swap", "auto", "pending", "score"))
    scenario = parser.parse_args().scenario
    app = QApplication([sys.argv[0]])
    window = MainWindow()
    window.setWindowTitle(f"66将棋GUI 第6段階 手動確認 / {scenario}")
    fixture = ROOT / "tests/fixtures/usi_engine.py"
    mode = {"auto": "repetition", "pending": "impasse_white_ignore_quit"}.get(scenario, "normal")

    def fixture_worker(**kwargs):
        timeouts = EngineTimeouts(quit_ms=5000) if scenario == "pending" else EngineTimeouts()
        return AIWorker(arguments=("-u", str(fixture), mode), timeouts=timeouts, **kwargs)

    if scenario == "settings":
        window.show()
        open_scenario(window, scenario)
        return app.exec()
    with patch("source.controller.game_controller.AIWorker", side_effect=fixture_worker):
        window.show()
        open_scenario(window, scenario)
        return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
