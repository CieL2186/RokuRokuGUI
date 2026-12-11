"""Run the stage 7 real-engine games and native GUI endurance test."""

import argparse
from array import array
import hashlib
import os
import statistics
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "windows"
from PySide6.QtCore import Qt
from stage5_gui import Run, nnue, NNUE, Position, move_from_usi


class EnduranceRun(Run):
    def __init__(self, stream):
        super().__init__(stream)
        self.pid = os.getpid()
        self.pulses = array("Q")
        self.pulse.setTimerType(Qt.TimerType.PreciseTimer)
        self.pulse.timeout.connect(self.record_gap)
        self.controller._confirm_rematch = self.cancel_rematch_for_trial
        self.gaps_by_state = {}
        self.last_replay = None
        self.last_snapshot = None

    def cancel_rematch_for_trial(self, *_):
        self.emit("confirm_cancelled", match_id=self.match._match_id)
        return False

    def record_gap(self):
        if len(self.pulses) < 2:
            return
        gap = (self.pulses[-1] - self.pulses[-2]) / 1e6
        state = self.match.state.name
        if self.match.is_ended() and self.controller._engines:
            state = "REAPING"
        self.gaps_by_state.setdefault(state, array("d")).append(gap)
        if gap > 250:
            self.emit("pulse_exceeded", gap_ms=gap, state=state, ply=self.ply)
        elif gap > 100:
            self.emit("pulse_elevated", gap_ms=gap, state=state, ply=self.ply,
                      replay_in_gap_ms=self.interval_overlap(self.last_replay),
                      snapshot_in_gap_ms=self.interval_overlap(self.last_snapshot))

    def interval_overlap(self, interval):
        if interval is None:
            return 0
        start, end = interval
        return max(0, min(end, self.pulses[-1]) - max(start, self.pulses[-2])) / 1e6

    def snapshot(self, label):
        start = time.perf_counter_ns()
        super().snapshot(label)
        end = time.perf_counter_ns()
        self.last_snapshot = (start, end)
        self.emit("snapshot_cost", label=label, elapsed_ms=(end-start)/1e6)

    def assert_reaped(self):
        super().assert_reaped()
        self.pids.clear()

    def finish_game(self):
        for key, row in self.searches.items():
            match_id, search_id, side = key
            self.emit("search", match_id=match_id, search_id=search_id, side=side, **row)
            assert row["position"] == row["expected_position"]
            assert row["go"] == {"black": "go nodes 372000", "white": "go movetime 300"}[side]
            assert self.search_pids.setdefault((match_id, side), row["pid"]) == row["pid"]
            if "committed_ns" in row:
                assert row["sent_ns"] <= row["bestmove_ns"] <= row["committed_ns"]
        self.searches.clear()
        self.expected.clear()
        self.search_pids.clear()
        self.thread_ids.clear()
        self.statuses.clear()
        self.results.clear()


def statistics_for(values):
    ordered = sorted(values)
    return dict(count=len(ordered), median=statistics.median(ordered), p95=ordered[int(.95*(len(ordered)-1))],
                p99=ordered[int(.99*(len(ordered)-1))], maximum=ordered[-1],
                over_250=sum(gap > 250 for gap in ordered), excess_max=max(0, ordered[-1]-25))


def replay(texts, position):
    replayed = Position()
    for text in texts:
        move = move_from_usi(text)
        assert replayed.is_legal_move(move), text
        assert replayed.do_move(move), text
    assert replayed.get_board() == position.get_board()
    assert replayed.get_hands() == position.get_hands()
    assert replayed.get_side_to_move() == position.get_side_to_move()


def games(run, mode, limit, seconds):
    start = time.monotonic()
    deadline = start + seconds
    next_sample = start + 30
    run.soak_deadline = deadline
    completed = total_plies = started = 0
    while time.monotonic() < deadline and (limit is None or completed < limit):
        block = completed // 10 + 1
        run.start(nnue("nodes", 372000), nnue("movetime", 300))
        started += 1
        run.wait(lambda: run.match.state.name != "PREPARING")
        run.snapshot("ready")
        while not run.match.is_ended() and run.ply < 160 and time.monotonic() < deadline:
            run.app.processEvents()
            if time.monotonic() >= next_sample:
                run.snapshot("periodic")
                next_sample += 30
            time.sleep(.001)
        result = run.match.result
        reason = result.reason.name if result else ("PLY_LIMIT" if run.ply >= 160 else "TIME_LIMIT")
        moves = [move.to_usi() for move in run.match.position.get_move_history()]
        replay_start = time.perf_counter_ns()
        replay(moves, run.match.position)
        run.last_replay = (replay_start, time.perf_counter_ns())
        for row in run.rows():
            assert row["go"] in ("go nodes 372000", "go movetime 300"), row
        total_plies += len(moves)
        assert run.window.isVisible() and os.getpid() == run.pid
        assert reason not in {"ENGINE_ERROR", "INTERNAL_ERROR", "ILLEGAL_MOVE", "INTERRUPTED"}, reason
        run.emit("game", index=started, block=block, reason=reason, plies=len(moves),
                 outcome=result.outcome.name if result else None, moves=moves)
        if result:
            run.wait(lambda: not run.controller._engines)
            run.assert_reaped()
        else:
            run.interrupt()
        run.finish_game()
        run.snapshot("reaped")
        completed += reason != "TIME_LIMIT"
    duration = time.monotonic() - start
    run.snapshot("final")
    gaps = [(b-a)/1e6 for a, b in zip(run.pulses, run.pulses[1:])]
    if gaps:
        run.emit("gaps", **statistics_for(gaps))
    for state, values in run.gaps_by_state.items():
        run.emit("gaps", state=state, **statistics_for(values))
    run.emit("trial", mode=mode, pid=run.pid, seconds=duration, started=started,
             completed=completed, plies=total_plies)
    assert duration >= seconds if limit is None else completed == limit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("pilot", "games", "endurance"))
    parser.add_argument("log", type=Path)
    parser.add_argument("--seconds", type=int, help="override duration for a diagnostic control")
    parser.add_argument("--no-debug-log", action="store_true", help="disable GUI log retention")
    args = parser.parse_args()
    if args.seconds is not None and args.seconds < 1:
        parser.error("--seconds must be positive")
    with args.log.open("w", encoding="utf-8") as stream:
        run = EnduranceRun(stream)
        if args.no_debug_log:
            run.controller._debug_log_callback = lambda _: None
        run.emit("engine_hashes", **{item: hashlib.sha256(path.read_bytes()).hexdigest()
                 for item, path in {"nnue": NNUE, "eval": NNUE.parent / "eval/nn.bin"}.items()})
        try:
            games(run, args.mode, {"pilot": 1, "games": 30, "endurance": None}[args.mode],
                  args.seconds or (180 if args.mode == "pilot" else 1800))
        finally:
            run.close()


if __name__ == "__main__":
    main()
