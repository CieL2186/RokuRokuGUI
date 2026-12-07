"""Exercise stage 5 through the live settings dialog and instrument real USI."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox

from source.core.move import Move
from source.core.position import Position
from source.controller.game_controller import AIPlayer
from source.engine.ai_worker import AIWorker
from source.engine.search_limits import SearchMode
from source.engine.usi_parser import move_from_usi
from source.engine.usi_process import USIProcess
from source.gui.main_window import MainWindow
from stage4_runtime import process_memory, same_process, thread_counts

NNUE = ROOT.parent / "RokuRokuShogi_nnue/build/NNUE/YaneuraOu-NNUE.exe"
MATERIAL = ROOT.parent / "RokuRokuShogi-after_GPW/build/Material/YaneuraOu-Debug-Material.exe"
ORIGINAL_MATERIAL = ROOT.parent / "RokuRokuShogi/build/Material/YaneuraOu-Debug-Material.exe"
HISTORY = json.loads((ROOT / "stage4-results/nnue-mate-history.json").read_text(encoding="utf-8"))


class Run:
    def __init__(self, stream):
        self.stream = stream
        self.app = QApplication([])
        self.window = MainWindow()
        self.window.show()
        self.controller = self.window.controller
        self.match = self.controller.match_controller
        self.searches = {}
        self.expected = {}
        self.pids = {}
        self.thread_ids = {}
        self.search_pids = {}
        self.closing_match_id = None
        self.soak_deadline = None
        self.results = []
        self.statuses = []
        self.pulses = []
        self.pulse = QTimer(self.window)
        self.pulse.timeout.connect(lambda: self.pulses.append(time.perf_counter_ns()))
        self.pulse.start(25)
        self.instrument()

    def emit(self, event, **fields):
        print(json.dumps(dict(event=event, ns=time.perf_counter_ns(), **fields), ensure_ascii=False),
              file=self.stream, flush=True)

    def instrument(self):
        run = self
        send, stdout = USIProcess.send_line, AIWorker._on_stdout
        started = AIWorker._on_started
        bestmove = AIWorker._on_bestmove
        start_turn = AIPlayer.start_turn

        def start_turn_hook(player, request):
            if run.soak_deadline is not None and (run.ply >= 160 or time.monotonic() >= run.soak_deadline):
                return
            history = [move.to_usi() for move in run.match.position.get_move_history()]
            position = "position startpos" + (" moves " + " ".join(history) if history else "")
            key = (request.match_id, request.search_id, request.side)
            run.expected[key] = dict(expected_position=position, ply_before=len(history),
                                     phase=run.match.position.get_phase())
            thread_id = id(player._thread)
            assert run.thread_ids.setdefault((request.match_id, request.side), thread_id) == thread_id
            assert not run.controller._awaiting_ready
            return start_turn(player, request)

        def started_hook(worker):
            pid = worker._process.process_id
            identity = process_memory(pid)
            assert identity is not None, pid
            run.pids[pid] = identity["created_100ns"]
            run.emit("process", side=worker.side, pid=pid, **identity)
            return started(worker)

        def send_hook(process, command):
            ok = send(process, command)
            sent_ns = time.perf_counter_ns()
            worker = process.parent()
            active = worker._active_search
            pid = worker._process.process_id if worker._process else None
            run.emit("send", side=worker.side, pid=pid, command=command, ok=ok)
            if ok and command.startswith("go "):
                request = active.request
                key = (request.match_id, request.search_id, request.side)
                run.searches[key] = dict(go=command, position=active.position_command,
                                         timeout_ms=active.response_timeout_ms, sent_ns=sent_ns,
                                         pid=pid, **run.expected[key])
                worker.stage5_search = run.searches[key]
            return ok

        def stdout_hook(worker, line):
            row = getattr(worker, "stage5_search", None)
            if row and "bestmove_ns" not in row and line.startswith("info "):
                for field, value in re.findall(r"\b(nodes|time) (\d+)", line.split(" string ", 1)[0]):
                    row[field] = int(value)
            run.emit("receive", side=worker.side, line=line)
            return stdout(worker, line)

        def bestmove_hook(worker, line):
            row = getattr(worker, "stage5_search", None)
            if row is not None:
                row.update(bestmove_ns=time.perf_counter_ns(), bestmove=line)
            return bestmove(worker, line)

        AIWorker._on_started = started_hook
        AIPlayer.start_turn = start_turn_hook
        USIProcess.send_line = send_hook
        AIWorker._on_stdout = stdout_hook
        AIWorker._on_bestmove = bestmove_hook

        move_callback = self.match.on_move_played
        status_callback = self.match.on_status_changed
        end_callback = self.match.on_game_over
        debug_callback = self.controller._debug_log

        def debug(message):
            self.emit("debug", message=message)
            debug_callback(message)

        def played(side, move):
            timestamp = time.perf_counter_ns()
            key = (self.match._match_id, self.match._search_id, side)
            row = self.searches.get(key)
            if row is not None and "committed_ns" not in row:
                row.update(committed_ns=timestamp, ply=self.ply)
            self.emit("move", side=side, move=move.to_usi(), ply=self.ply,
                      phase=self.match.position.get_phase(),
                      remaining=self.match.match_clock.snapshot_remaining())
            move_callback(side, move)

        def status(message):
            self.statuses.append(message)
            self.emit("status", message=message)
            status_callback(message)

        def ended(result):
            self.results.append(result)
            self.emit("ended", result=result, ply=self.ply)
            end_callback(result)

        self.match.on_move_played = played
        self.match.on_status_changed = status
        self.match.on_game_over = ended
        self.controller._debug_log = debug

    @property
    def ply(self):
        return len(self.match.position.get_move_history())

    def wait(self, predicate, timeout=20):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.app.processEvents()
            if time.monotonic() >= deadline:
                raise TimeoutError(self.statuses[-4:])
            time.sleep(.001)

    def start(self, black=None, white=None, *, clock="no_time", common=False,
              main=(0, 0), byoyomi=(2000, 2000), increment=(1500, 2000),
              lose=False, invalid=False):
        dialog = self.window.match_setting_dialog
        problems = []

        def fill():
            try:
                getattr(dialog, clock + "_radio").click()
                dialog.lose_on_time_check.setChecked(lose)
                dialog.time_common_check.setChecked(False)
                dialog.byoyomi_common_check.setChecked(byoyomi[0] == byoyomi[1])
                dialog.byoyomi_sec_spin.setValue(byoyomi[0] // 1000)
                dialog.byoyomi_ms_spin.setValue(byoyomi[0] % 1000)
                dialog.increment_common_check.setChecked(False)
                dialog.search_common_check.setChecked(common)
                for side, engine, minutes, byo, inc in zip(
                    ("black", "white"), (black, white), main, byoyomi, increment
                ):
                    if engine is None:
                        getattr(dialog, side + "_human_radio").click()
                    else:
                        getattr(dialog, side + "_engine_radio").click()
                        combo = getattr(dialog, side + "_engine_combo")
                        path = str(engine[0])
                        if combo.findText(path) < 0:
                            combo.addItem(path)
                        combo.setCurrentIndex(combo.findText(path))
                        mode = SearchMode(engine[1])
                        _, modes, fields = dialog._search_rows["common" if common else side]
                        modes.setCurrentIndex(modes.findData(mode))
                        if mode in fields:
                            fields[mode].setText(str(engine[2]))
                    getattr(dialog, side + "_main_min_spin").setValue(minutes)
                    for label, value in (("byoyomi", byo), ("increment", inc)):
                        getattr(dialog, f"{side}_{label}_sec_spin").setValue(value // 1000)
                        getattr(dialog, f"{side}_{label}_ms_spin").setValue(value % 1000)
                button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
                button.click()
                if invalid:
                    assert dialog.isVisible() and dialog.search_error_label.text()
                    self.emit("invalid_settings", message=dialog.search_error_label.text())
                    dialog.reject()
                else:
                    assert not dialog.isVisible(), dialog.search_error_label.text()
            except Exception as exc:
                problems.append(exc)
                dialog.reject()

        QTimer.singleShot(0, fill)
        before = self.match._match_id
        self.window._on_match_clicked()
        if problems:
            raise problems[0]
        if invalid:
            assert self.match._match_id == before and not self.match.is_ended()
        else:
            self.wait(lambda: self.match._match_id > before)

    def human(self, move=None):
        player = self.match.current_player()
        assert player.is_human
        position = self.match.position
        side = self.match.current_side()
        if move is None:
            if self.ply < 12:
                move = next(
                    move for piece, count in position.get_hands()[side].items() if count
                    for square in position.get_board()
                    if position.is_legal_move(move := Move(None, square, drop_piece=piece))
                )
            else:
                move = sorted(position.get_all_legal_moves(), key=lambda item: item.to_usi())[0]
        assert position.is_legal_move(move), move.to_usi()
        before = self.ply
        if move.is_drop:
            stand = self.window.black_hand_stand if side == "black" else self.window.white_hand_stand
            stand.hand_piece_clicked.emit(side, move.drop_piece)
        else:
            self.window.board_widget.square_clicked.emit(move.from_square)
        self.window.board_widget.square_clicked.emit(move.to_square)
        if player._pending_promotion_moves:
            (self.window.promote_button if move.promote else self.window.no_promote_button).click()
        assert self.ply == before + 1, move.to_usi()
        assert position.get_move_history()[-1].to_usi() == move.to_usi()
        assert self.window.move_list_widget.count() == self.ply

    def until(self, target):
        while self.ply < target:
            self.wait(lambda: self.match.state.name != "PREPARING")
            assert not self.match.is_ended(), self.statuses[-4:]
            if self.match.current_player().is_human:
                self.human()
            else:
                before = self.ply
                self.wait(lambda: self.ply > before or self.match.is_ended())
                assert self.ply > before, self.statuses[-4:]

    def snapshot(self, label):
        processes = {pid: sample for pid, created in list(self.pids.items())
                     if (sample := same_process(pid, created)) is not None}
        processes[os.getpid()] = process_memory(os.getpid())
        self.emit("snapshot", label=label, processes=processes, threads=thread_counts(processes),
                  ai_threads=sum(player.is_busy for player in self.controller._engines.values()),
                  ply=self.ply, log_blocks=self.window.debug_window.log_edit.document().blockCount(),
                  match_id=self.match._match_id, phase=self.match.position.get_phase(),
                  clock_history=len(self.match._clock_history))

    def interrupt(self):
        started = time.perf_counter_ns()
        self.window.interrupt_match_action.trigger()
        self.emit("operation_return", operation="interrupt",
                  elapsed_ms=(time.perf_counter_ns() - started) / 1e6)
        self.wait(lambda: not self.controller._engines)
        self.assert_reaped()

    def assert_reaped(self):
        assert not self.controller._engines
        assert not [pid for pid, created in self.pids.items() if same_process(pid, created)]

    def rows(self):
        return [row for key, row in self.searches.items() if key[0] == self.match._match_id]

    def close(self):
        started = time.perf_counter_ns()
        self.window.close()
        self.emit("operation_return", operation="close",
                  elapsed_ms=(time.perf_counter_ns() - started) / 1e6)
        self.wait(lambda: not self.window.isVisible())
        self.assert_reaped()
        if self.closing_match_id is not None:
            assert self.match._match_id == self.closing_match_id and self.ply == 0
        for key, row in self.searches.items():
            self.emit("search", match_id=key[0], search_id=key[1], side=key[2], **row)
            assert row["position"] == row["expected_position"], row
            assert self.search_pids.setdefault((key[0], key[2]), row["pid"]) == row["pid"], row
            if "committed_ns" in row:
                assert row["sent_ns"] <= row["bestmove_ns"] <= row["committed_ns"], row
        self.emit("pulse", count=len(self.pulses),
                  max_gap_ms=max((b - a for a, b in zip(self.pulses, self.pulses[1:])), default=0) / 1e6)


def nnue(mode, value=None):
    return NNUE, mode, value


def cases(run, case):
    match = run.match
    if case == 1:
        run.start()
        assert not run.window.match_setting_dialog.search_group.isEnabled()
        expected = Position()
        for text in HISTORY:
            move = move_from_usi(text)
            assert expected.do_move(move)
            run.human(move)
            assert match.position.get_board() == expected.get_board()
            assert match.position.get_hands() == expected.get_hands()
            assert match.current_side() == expected.get_side_to_move()
            assert match.position.get_phase() == expected.get_phase()
            assert run.window.board_widget._board == expected.get_board()
        assert [result for result in run.results if result is not None] == ["white"] and run.ply == 44
        position = match.position
        side = match.current_side()
        assert position.is_in_check(side)
        assert not any(position.is_legal_move(Move(None, square, drop_piece=piece))
                       for piece, count in position.get_hands()[side].items() if count
                       for square, value in position.get_board().items() if value is None)
    elif case == 2:
        run.start(white=nnue("depth", 4), clock="time_main", main=(2, 3))
        run.until(2)
        balance = match.match_clock.snapshot_remaining()
        history = [m.to_usi() for m in match.position.get_move_history()]
        board, hands = match.position.get_board(), match.position.get_hands()
        engine = run.controller._engines["white"]
        thread = engine._thread
        run.until(4)
        run.window._on_undo_clicked()
        assert run.ply == 2 and engine._thread is thread
        assert match.match_clock.snapshot_remaining() == balance
        assert [m.to_usi() for m in match.position.get_move_history()] == history
        assert match.position.get_board() == board and match.position.get_hands() == hands
        assert run.window.move_list_widget.count() == 2
        run.until(4)
        assert len({row["pid"] for row in run.rows()}) == 1
        assert all(row["go"] == "go depth 4" for row in run.rows())
        assert run.rows()[1]["position"] == run.rows()[2]["position"]
    elif case == 3:
        run.start(black=nnue("clock"), clock="byoyomi")
        run.until(1)
        run.wait(lambda: match.match_clock.visible_remaining_ms("white") == 0, 4)
        run.human()
        assert not match.is_ended()
        assert match.match_clock.visible_remaining_ms("black") > 0
        assert run.rows()[0]["go"] == "go btime 0 wtime 0 byoyomi 2000"
    elif case == 4:
        run.start(nnue("clock"), nnue("clock"), clock="byoyomi", byoyomi=(2000, 3000))
        assert match.state.name == "PREPARING" and run.ply == 0
        run.until(4)
        assert [row["go"] for row in run.rows()[:4]] == [
            "go btime 0 wtime 0 byoyomi 2000", "go btime 0 wtime 0 byoyomi 3000"
        ] * 2
        assert len({row["pid"] for row in run.rows()}) == 2
    elif case == 5:
        run.start(black=nnue("clock"), clock="increment", lose=True)
        run.until(1)
        balance = match.match_clock.snapshot_remaining()
        assert 0 < balance["black"] < 1500 and balance["white"] == 0
        run.until(3)
        assert run.rows()[0]["go"] == "go btime 0 wtime 0 binc 1500 winc 2000"
        assert run.rows()[1]["go"].startswith(f'go btime {balance["black"]} wtime ')
        run.interrupt()
        before = match._match_id
        run.window._on_undo_clicked()
        run.wait(lambda: match._match_id > before)
        run.until(3)
        assert run.rows()[0]["go"] == run.searches[(before, 2, "black")]["go"]
    elif case in (6, 7):
        if case == 6:
            run.start(nnue("nodes", 372000), nnue("movetime", 300))
            expected = {"go nodes 372000", "go movetime 300"}
        else:
            run.start(nnue("depth", 4), (MATERIAL, "depth", 4), common=True)
            expected = {"go depth 4"}
        run.until(20)
        rows = [row for row in run.rows() if "committed_ns" in row]
        assert {row["go"] for row in rows} == expected
        assert len({row["pid"] for row in rows}) == 2
        assert len({row["phase"] for row in rows}) == 2
        if case == 6:
            for command in expected:
                for phase in ("配置", "対局"):
                    assert sum(row["go"] == command and row["phase"] == phase for row in rows) >= 3
    elif case == 8:
        run.start(black=nnue("movetime", 300), clock="byoyomi", byoyomi=(125, 3000), lose=True)
        run.wait(match.is_ended)
        assert [result for result in run.results if result is not None] == ["white"] and run.ply == 0
        assert run.rows()[0]["go"] == "go movetime 300"
        assert match.match_clock.visible_remaining_ms("black") == 0
        run.wait(lambda: not run.controller._engines)
        run.start(white=nnue("movetime", 300), clock="byoyomi", byoyomi=(1000, 3000), lose=True)
        run.until(2)
        run.wait(match.is_ended, 3)
        assert run.ply == 2 and [result for result in run.results if result is not None] == ["white", "white"]
        before = match._match_id
        run.window._on_undo_clicked()
        run.wait(lambda: match._match_id > before and match.state.name != "PREPARING")
        assert run.ply == 0
        run.until(2)
        assert run.rows()[0]["go"] == "go movetime 300"
    elif case == 9:
        run.start(black=nnue("clock"), clock="time_main")
        run.until(1)
        assert run.rows()[0]["go"] == "go movetime 300"
        assert "0ms" in run.window.debug_window.log_edit.toPlainText()
        run.start(black=nnue("clock"), invalid=True)
    if not match.is_ended():
        run.interrupt()


def soak(run):
    started = time.monotonic()
    end = started + 600
    run.soak_deadline = end
    next_sample = started + 30
    for index in range(1, 11):
        if time.monotonic() >= end:
            break
        run.start(nnue("nodes", 372000), nnue("movetime", 300))
        run.snapshot("start")
        run.wait(lambda: run.match.state.name != "PREPARING")
        run.snapshot("ready")
        while not run.match.is_ended() and run.ply < 160 and time.monotonic() < end:
            run.app.processEvents()
            if time.monotonic() >= next_sample:
                run.snapshot("periodic")
                next_sample += 30
            time.sleep(.001)
        if run.match.is_ended():
            reason = "ended" if run.results[-1] in ("black", "white") else "ai_error"
            if reason == "ai_error" and any(
                row.get("bestmove", "").split()[:1] == ["resign"] for row in run.rows()
            ):
                reason = "known_resign"
        else:
            reason = "ply_limit" if run.ply >= 160 else "time_limit"
        run.emit("soak_result", index=index, reason=reason, ply=run.ply,
                 status=run.statuses[-1])
        assert run.ply <= 160
        run.snapshot(reason)
        if run.match.is_ended():
            run.wait(lambda: not run.controller._engines)
            run.assert_reaped()
        else:
            run.interrupt()
        run.snapshot("reaped")
        assert reason != "ai_error", run.statuses[-4:]
    run.soak_deadline = None
    run.start(nnue("movetime", 60000), nnue("movetime", 60000))
    run.wait(lambda: bool(run.rows()))
    old_pids = dict(run.pids)
    run.start(nnue("movetime", 60000), nnue("movetime", 60000))
    run.wait(lambda: bool(run.rows()))
    assert not any(same_process(pid, created) for pid, created in old_pids.items())
    assert run.ply == 0
    run.controller.new_game_from_settings(run.window.match_setting_dialog.get_settings())
    assert run.controller._after_reap is not None
    run.closing_match_id = run.match._match_id


def original_material(run):
    run.start(black=(ORIGINAL_MATERIAL, "depth", 1))
    run.wait(run.match.is_ended)
    rows = run.rows()
    assert run.ply == 0 and len(rows) == 1
    assert rows[0]["bestmove"].split()[0] == "1g1f"
    assert any("AIエラー" in status for status in run.statuses)
    run.wait(lambda: not run.controller._engines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=[str(i) for i in range(1, 10)] + ["soak", "original-material"])
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    with args.log.open("w", encoding="utf-8") as stream:
        run = Run(stream)
        engines = {"nnue": NNUE, "nnue_eval": NNUE.parent / "eval/nn.bin"}
        if args.case == "7":
            engines["material"] = MATERIAL
        if args.case == "original-material":
            engines = {"original_material": ORIGINAL_MATERIAL}
        if args.case != "1":
            run.emit("engine_hashes", **{
                name: hashlib.sha256(path.read_bytes()).hexdigest()
                for name, path in engines.items()
            })
        try:
            if args.case == "soak":
                soak(run)
            elif args.case == "original-material":
                original_material(run)
            else:
                cases(run, int(args.case))
            run.emit("checks_passed", case=args.case)
        finally:
            run.close()


if __name__ == "__main__":
    main()
