"""Exercise production AI cleanup in isolated processes, with or without the GUI."""

import argparse
import ctypes
from functools import partial
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "usi_engine.py"


def trace(event, request=None, **details):
    record = {
        "event": event,
        "time_ns": time.perf_counter_ns(),
        "tid": threading.get_native_id(),
        **details,
    }
    if request is not None:
        record.update(match_id=request.match_id, search_id=request.search_id, side=request.side)
    os.write(1, (json.dumps(record) + "\n").encode("utf-8"))


def run_child(cycles, gui=False, engine=None, delay_ms=25, games=1):
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
    sys.path.insert(0, str(ROOT))
    import PySide6
    import shiboken6
    from contextlib import nullcontext
    from PySide6.QtCore import QCoreApplication, QTimer, qVersion
    from source.controller import game_controller
    from source.controller.match_controller import SearchRequest

    if gui:
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
    else:
        app = QCoreApplication([])
    engine_path = str(engine) if engine else sys._base_executable
    trace("begin", gui=gui, engine=engine_path, cycles=cycles,
          python=sys.version.split()[0], pyside=PySide6.__version__,
          shiboken=shiboken6.__version__, qt=qVersion(), pid=os.getpid())

    # The real engine runs with no substitutions. For the fixture, supply only
    # its command-line arguments and leave AIPlayer's production lifecycle intact.
    arguments = ("-u", str(FIXTURE), "gui" if gui else "normal")
    fixture_worker = partial(game_controller.AIWorker, arguments=arguments)
    engine_setup = (nullcontext() if engine else
                    patch.object(game_controller, "AIWorker", fixture_worker))

    if gui:
        with engine_setup:
            return run_gui(app, QTimer, engine_path, cycles, delay_ms, games)

    player = game_controller.AIPlayer("black", engine_path, debug_log_callback=lambda _: None)
    count = 0
    engine_failed = False

    class Match:
        def is_current_search(self, request):
            return request.search_id == count + 1

        def get_position_command(self):
            return "position startpos"

        def submit_ai_move(self, request, move):
            nonlocal count
            if not self.is_current_search(request):
                app.exit(3)
                return False
            count += 1
            trace("gui_move", request)
            if count < cycles:
                player.start_turn(SearchRequest(1, count + 1, player.side))
            return True

        def submit_ai_error(self, request, error):
            nonlocal engine_failed
            engine_failed = True
            trace("gui_engine_error", request, error=error)
            return True

    player.set_match_controller(Match())
    player.idle.connect(lambda _: QTimer.singleShot(0, app.quit))
    with engine_setup:
        player.start_turn(SearchRequest(1, 1, player.side))
        code = app.exec()
    trace("complete", completed=count, busy=player.is_busy)
    return code or (4 if engine_failed else int(count != cycles or player.is_busy))


def run_gui(app, QTimer, engine_path, plies, delay_ms, games):
    import random
    from source.controller.match_controller import GameState
    from source.core.move import Move
    from source.gui.main_window import MainWindow

    window = MainWindow()
    controller = window.controller
    match = controller.match_controller
    move_callback = match.on_move_played
    status_callback = match.on_status_changed
    refresh_callback = match.on_position_changed
    game = 0
    engine_error = False

    def record_move(side, move):
        trace("gui_move", match=game, side=side, move=move.to_usi(),
              ply=len(match.position.get_move_history()), phase=match.position.get_phase())
        move_callback(side, move)

    def record_status(status):
        nonlocal engine_error
        if "AIエラー" in status:
            engine_error = True
            trace("gui_engine_error", match=game, error=status)
        status_callback(status)

    def refresh(position):
        ply = len(position.get_move_history())
        trace("gui_refresh_enter", match=game, ply=ply, phase=position.get_phase())
        refresh_callback(position)
        trace("gui_refresh_done", match=game, ply=ply)

    def new_match():
        nonlocal game
        game += 1
        trace("gui_game_start", match=game, engine=engine_path)
        controller.new_game_from_settings({
            "black_player": "Human", "white_player": "AI",
            "white_engine_path": engine_path, "time_mode": "none",
        })

    def advance():
        position = match.position
        ply = len(position.get_move_history())
        if match.is_ended() or ply >= plies:
            if controller.white_player.is_busy:
                return
            trace("gui_game_done", match=game, ply=ply, ended=match.is_ended(),
                  engine_error=engine_error)
            if engine_error or game == games:
                timer.stop()
                window.close()
                return
            new_match()
            return
        if match.state != GameState.WAIT_HUMAN:
            return
        if position.get_phase() == "配置":
            index = ply // 2
            move = Move(None, "654321"[index] + "f", drop_piece="KGSNLR"[index])
        else:
            legal = position.get_all_legal_moves()
            if not legal:
                trace("gui_no_human_move", match=game, ply=ply)
                timer.stop()
                window.close()
                return
            captures = [move for move in legal if position.get_piece_at(move.to_square)]
            move = random.Random(game * 1000 + ply).choice(captures or legal)
        trace("gui_input", match=game, ply=ply, move=move.to_usi())
        if move.is_drop:
            window.black_hand_stand.hand_piece_clicked.emit("black", move.drop_piece)
        else:
            window.board_widget.square_clicked.emit(move.from_square)
        window.board_widget.square_clicked.emit(move.to_square)
        if controller.black_player._pending_promotion_moves is not None:
            button = window.promote_button if move.promote else window.no_promote_button
            button.click()
        if len(match.position.get_move_history()) == ply:
            trace("gui_input_rejected", match=game, ply=ply, move=move.to_usi())
            timer.stop()
            window.close()

    match.on_move_played = record_move
    match.on_status_changed = record_status
    match.on_position_changed = refresh
    timer = QTimer(window)
    timer.timeout.connect(advance)
    window.show()
    new_match()
    timer.start(delay_ms)
    code = app.exec()
    return code or (4 if engine_error else int(game != games or timer.isActive()
                                               or (not match.is_ended() and
                                                   len(match.position.get_move_history()) < plies)))


def summarize(log, returncode, timed_out):
    text = log.read_text(encoding="utf-8", errors="replace")
    events = []
    for line in text.splitlines():
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass  # A crash can interrupt a write, or faulthandler can interleave.
    native_crash = "fatal exception" in text.lower() or "fatal python error" in text.lower()
    completion = next((event for event in events if event["event"] == "complete"), None)
    return {
        "log": str(log),
        "returncode": returncode,
        "exit_hex": f"0x{returncode & 0xffffffff:08X}" if returncode is not None else None,
        "timed_out": timed_out,
        "native_crash": native_crash or returncode in (0xC0000005, -1073741819, -11, -6),
        "moves": sum(event["event"] == "gui_move" for event in events),
        "completed_and_idle": None if completion is None else not completion["busy"],
        "games": [event for event in events if event["event"] == "gui_game_done"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--cycles", type=int, default=200)
    parser.add_argument("--timeout", type=float, default=45)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--gui", action="store_true", help="exercise a full MainWindow")
    parser.add_argument("--engine", type=Path, help="use a local USI executable")
    parser.add_argument("--games", type=int, default=1, help="games per GUI trial")
    parser.add_argument("--delay-ms", type=int, default=25, help="GUI input timer interval")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.engine:
        args.engine = args.engine.resolve(strict=True)
    if args.child:
        return run_child(args.cycles, args.gui, args.engine, args.delay_ms, args.games)
    output = args.out or Path(tempfile.mkdtemp(prefix="66gui-engine-diagnostic-"))
    output.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ)
    if args.gui:
        environment.setdefault("QT_QPA_PLATFORM", "offscreen")
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, (sysconfig.get_path("purelib"), environment.get("PYTHONPATH")))
    )
    summaries = []
    for run in range(1, args.repeats + 1):
        log = output / f"{run:02d}-production.log"
        command = [sys._base_executable, "-u", "-X", "faulthandler", __file__, "--child",
                   "--cycles", str(args.cycles)]
        if args.gui:
            command.extend(("--gui", "--games", str(args.games), "--delay-ms", str(args.delay_ms)))
        if args.engine:
            command.extend(("--engine", str(args.engine)))
        code = None
        timed_out = False
        with log.open("wb") as stream:
            try:
                code = subprocess.run(command, cwd=ROOT, env=environment, stdout=stream, stderr=subprocess.STDOUT,
                                      timeout=args.timeout, check=False).returncode
            except subprocess.TimeoutExpired:
                timed_out = True
        summary = {"run": run, **summarize(log, code, timed_out)}
        summaries.append(summary)
        print(json.dumps(summary), flush=True)
    (output / "summary.json").write_text(json.dumps(summaries, indent=2), encoding="utf-8")
    print(output)
    return int(any(run["returncode"] != 0 for run in summaries))


if __name__ == "__main__":
    raise SystemExit(main())
