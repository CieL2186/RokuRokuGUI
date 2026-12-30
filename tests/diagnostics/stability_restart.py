"""Exercise main.main() in fresh processes and verify one terminal undo and restart per process."""
from pathlib import Path
from unittest.mock import patch
import sys
from tempfile import TemporaryDirectory
import traceback

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/diagnostics"))
import stability
import stability_worker


def exercise(task, out):
    import main
    from PySide6.QtCore import QSettings, QTimer
    from qt_test_support import destroy_widgets
    from source.engine.search_limits import SearchMode, SearchSettings
    from stability_measure import copied_engine
    from source.controller.match_controller import GameState

    windows = []
    progress = []
    failures = []
    def setup():
        w = window_class(kifu_settings=QSettings(str(Path(temp) / "prefs.ini"), QSettings.Format.IniFormat))
        windows.append(w)
        game = w.controller
        match = game.match_controller
        limit = SearchSettings(SearchMode.NODES, 12000)
        settings = dict(black_player="AI", white_player="AI", black_engine_path=engine, white_engine_path=engine,
                        time_mode="main_time", main_time_min=5, ai_move_min_ms=0, show_game_result=False,
                        black_search_settings=limit, white_search_settings=limit)
        def log(stage):
            progress.append(dict(stage=stage, plies=len(game.position.move_history), state=match.state.name,
                                 id=match.match_id, balance=game.match_clock.snapshot_remaining()))
            print(progress[-1], flush=True)

        def step():
            try:
                ply = len(game.position.move_history)
                if not progress:
                    game.new_game_from_settings(settings)
                    log("start")
                elif progress[-1]["stage"] == "start" and ply >= 14 and game.can_pause_match():
                    w.flip_board_action.trigger()
                    assert game.pause_match()
                    log("pause")
                elif progress[-1]["stage"] == "pause" and game.can_resume_match():
                    assert game.resume_match()
                    log("resume")
                elif progress[-1]["stage"] == "resume" and ply >= 16:
                    game.interrupt_match()
                    log("interrupt")
                elif progress[-1]["stage"] == "interrupt" and match.is_ended() and not game._engines:
                    expected = match._clock_history[-game.undo_plies]
                    game.undo_move()
                    assert len(game.position.move_history) == ply - game.undo_plies
                    assert game.match_clock.snapshot_remaining() == expected
                    log("undo")
                elif progress[-1]["stage"] == "undo" and match.state is GameState.WAIT_AI:
                    game.new_game_from_settings(settings)
                    log("replacement")
                elif (progress[-1]["stage"] == "replacement" and match.state is GameState.WAIT_AI
                      and match.match_id != progress[-1]["id"] and 1 <= ply < 12):
                    log("close")
                    timer.stop()
                    w.close()
            except Exception:
                failures.append(traceback.format_exc())
                timer.stop()
                w.close()

        timer = QTimer(w)
        timer.timeout.connect(step)
        timer.start(10)
        return w

    window_class = main.MainWindow
    with TemporaryDirectory() as temp:
        engine, hashes = copied_engine(task["engine"], Path(temp) / "engine")
        with patch.object(main, "MainWindow", setup), patch.object(sys, "argv", ["main.py"]):
            code = main.main()
        assert code == 0 and not failures, failures
        w, = windows
        assert not w.isVisible() and not w.controller._engines
        assert not any(t.isActive() for t in w.findChildren(QTimer))
        destroy_widgets(w, w.debug_window)
    assert [r["stage"] for r in progress] == ["start", "pause", "resume", "interrupt", "undo", "replacement", "close"]
    return dict(progress=progress, engine_files=hashes)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    if len(sys.argv) == 2:
        stability_worker.run = exercise
        stability_worker.main()
    else:
        platform, engine, repeats = sys.argv[1:]
        if platform not in ("windows", "offscreen") or int(repeats) < 1:
            raise SystemExit("Invalid platform or trial count")
        stability.WORKER = Path(__file__).resolve()
        plan = {f"restart-{i}": stability.task("restart", engine=engine, platform=platform,
                                             timeout=60, script=stability.sha(stability.WORKER))
                for i in range(int(repeats))}
        folder, passed = stability.run(plan, "restart-" + platform, ROOT / "artifacts" / "stability")
        sys.exit(0 if passed else 1)
