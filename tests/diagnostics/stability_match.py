"""Real AI matches, clock observations and the 8,003-line mock workload."""
from collections import Counter, defaultdict
from contextlib import ExitStack
import sys
from time import get_clock_info, monotonic_ns, perf_counter_ns
from unittest.mock import patch

from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtWidgets import QApplication

from qt_test_support import destroy_widgets, run_events_for, wait_for_qt
from source.controller.game_controller import AIWorker
from source.controller.match_clock import MatchClock
from source.engine.match_transport import MatchTransport
from source.engine.search_limits import SearchMode, SearchSettings
from source.gui.main_window import MainWindow
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from source.kifu.ki2_reader import load_ki2
from stage4_runtime import process_memory, same_process
from stability_worker import ROOT, write
from stability_stats import stats


def resolution():
    readings = {}
    for clock in (monotonic_ns, perf_counter_ns):
        first = last = clock()
        steps = Counter()
        while clock() - first < 350_000_000:
            now = clock()
            if now > last:
                steps[now - last] += 1
                last = now
        readings[clock.__name__] = dict(info=vars(get_clock_info(clock.__name__[:-3])),
                                        minimum_ns=min(steps), common_ns=steps.most_common(5))
    return readings


def match(out, name, engine, mode="main_time", minimum=0, rounds=1):
    mock = name == "flood"
    window = MainWindow(kifu_settings=QSettings(str(out / (name + ".ini")), QSettings.Format.IniFormat))
    window.resize(1100, 620)
    window.show()
    QApplication.processEvents()
    game = window.controller
    controller = game.match_controller
    samples = defaultdict(list)
    turns, pids, starts, go, trace = [], {}, {}, {}, []
    timer = QTimer(window)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    last_tick = perf_counter_ns()

    def tick():
        nonlocal last_tick
        current = perf_counter_ns()
        samples["ticks"].append((current - last_tick) / 1e6)
        last_tick = current

    timer.timeout.connect(tick)

    def wait(predicate):
        assert wait_for_qt(predicate, seconds=20), (controller.state, controller.result)

    start, received, finish = MatchClock.start_turn, MatchClock.received_elapsed_ms, MatchClock.finish_turn
    wire, poll = MatchTransport._wire, MatchTransport.poll

    def on_start(clock, side, **kw):
        t = perf_counter_ns()
        start(clock, side, **kw)
        starts[side] = dict(side=side, start_ns=t, source=clock._turn_now.__name__ if clock._turn_now else "perf_counter",
                            start_clock=clock.turn_started_at)

    def on_received(clock, perf, **kw):
        item = starts.get(clock.current_side)
        if kw.get("delivered") and item is not None:
            item.update(accepted_ns=perf, delivered_ns=perf_counter_ns())
        return received(clock, perf, **kw)

    def on_finish(clock, side):
        value = finish(clock, side)
        item = starts.pop(side, None)
        if item and "accepted_ns" in item:
            item.update(charged_ms=value.elapsed_ms, remaining=clock.remaining_ms[side], round=trial,
                        ply=len(game.position.move_history), go_ns=go[side])
            item["search_ms"] = (item["accepted_ns"] - item["go_ns"]) / 1e6
            item["delivery_ms"] = (item["delivered_ns"] - item["accepted_ns"]) / 1e6
            item["turn_ms"] = (item["accepted_ns"] - item["start_ns"]) / 1e6
            item["receipt_elapsed_ns"] = item["accepted_ns"] - round(item["start_clock"] * 1e9)
            turns.append(item)
        return value

    def on_wire(worker, direction, line, stamp):
        if direction == ">" and line == "usi":
            pid = worker.process_id
            birth = process_memory(pid)["created_100ns"]
            pids[pid, birth] = stamp
        if direction == ">" and line.startswith("go "):
            go[worker.side] = stamp
        if direction == ">" or line.startswith("bestmove "):
            trace.append((stamp, worker.process_id, worker.side, direction, line))
        wire(worker, direction, line, stamp)

    def on_poll(worker, limit):
        result = poll(worker, limit)
        samples["batch"].append(len(result))
        return result

    limit = SearchSettings(SearchMode.NODES, 12_000)
    settings = dict(black_player="AI", white_player="Human" if mock else "AI",
                    black_engine_path=engine, white_engine_path=engine, time_mode=mode,
                    main_time_min=5, increment_ms=125, byoyomi_ms=2000, lose_on_time=True,
                    ai_move_min_ms=minimum, show_game_result=False,
                    black_search_settings=limit, white_search_settings=limit)
    args = ("-u", str(ROOT / "tests/fixtures/search_info_engine.py"), "wdl_flood",
            str(out / "gate"), str(out / "commands.txt"))
    with ExitStack() as stack:
        for owner, key, fn in ((MatchClock, "start_turn", on_start), (MatchClock, "received_elapsed_ms", on_received),
                               (MatchClock, "finish_turn", on_finish), (MatchTransport, "_wire", on_wire),
                               (MatchTransport, "poll", on_poll)):
            stack.enter_context(patch.object(owner, key, fn))
        if mock:
            from functools import partial
            stack.enter_context(patch("source.controller.game_controller.AIWorker", partial(AIWorker, arguments=args)))
        try:
            last_tick = perf_counter_ns()
            timer.start(5)
            for trial in range(rounds):
                game.new_game_from_settings(settings)
                if mock:
                    wait(lambda: len(game.position.move_history) >= 1)
                    assert game.evaluation_history().points and game.win_rate_history().points
                else:
                    pause_at, stop_at = (10, 16) if minimum else (20, 40)
                    wait(lambda: len(game.position.move_history) >= pause_at)
                    assert game.pause_match()
                    wait(lambda: controller.is_paused)
                    clock = controller.match_clock
                    before = [clock.visible_remaining_ms(s) for s in ("black", "white")]
                    run_events_for(100)
                    assert before == [clock.visible_remaining_ms(s) for s in ("black", "white")]
                    assert game.resume_match()
                    wait(lambda: len(game.position.move_history) >= stop_at or controller.is_ended())
                    if not minimum:
                        assert controller.battle_start.history_boundary == 12
                stamp = perf_counter_ns()
                for size in ((980, 680), (640, 420), (1100, 620)):
                    window.resize(*size)
                    QApplication.processEvents()
                    assert not window.grab().isNull()
                samples["reflow"].append((perf_counter_ns() - stamp) / 1e6)
                stamp = perf_counter_ns()
                if not controller.is_ended():
                    game.interrupt_match()
                wait(lambda: not game._engines and controller.is_ended())
                samples["exit"].append((perf_counter_ns() - stamp) / 1e6)
                assert not any(same_process(pid, birth) for pid, birth in pids)
                if mode != "none" and not mock:
                    verify_clock_record(game, out / f"{name}-{trial}.ki2")
        finally:
            timer.stop()
            if game._engines:
                game.interrupt_match()
            window.close()
            wait(lambda: not window.isVisible() and not game._engines)
            wait(lambda: not any(t.isActive() for t in window.findChildren(QTimer)))
            destroy_widgets(window, window.debug_window)
    assert len(pids) == rounds * (1 if mock else 2)
    assert turns and all(x["search_ms"] >= 0 for x in turns)
    excluded = (11, 12) if minimum else (21, 22)
    valid = [turn for turn in turns if turn["ply"] not in excluded]
    for field in ("search_ms", "delivery_ms", "turn_ms", "charged_ms"):
        samples[field] = [turn[field] for turn in valid]
    if not mock:
        assert all(t["receipt_elapsed_ns"] < 1_000_000 for t in valid if t["charged_ms"] == 0)
    result = dict(name=name, mode=mode, minimum=minimum, rounds=rounds, reaped=len(pids), n=len(valid),
                  zero=sum(turn["charged_ms"] == 0 for turn in valid), total_ms=sum(samples["charged_ms"]),
                  sources=Counter(turn["source"] for turn in valid), metrics={k: stats(v) for k, v in samples.items()})
    write(out / (name + ".json"), dict(result=result, turns=turns, samples=samples, trace=trace, pids=list(pids)))
    return result


def verify_clock_record(game, path):
    captured = game.capture_match_record()
    save_ki2(Ki2SavePlan(captured, path, Ki2OutputFormat.ENRICHED))
    record = load_ki2(path).record
    assert record == captured.record
    clock = game.match_clock
    sample = record.metadata.clock_snapshot.committed
    assert (sample.black_ms, sample.white_ms) == tuple(clock.remaining_ms[side] for side in ("black", "white"))


def exercise(task, out, engine):
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    if task["kind"] != "clock":
        result = match(out, task["kind"], engine, mode="none")
        return dict(result, required=[task["kind"] + ".json"])
    write(out / "resolution.json", resolution())
    cases = [("ordinary", "main_time", 0, 3), ("increment", "increment", 0, 2),
             ("byoyomi", "byoyomi", 0, 1), ("paced", "main_time", 500, 1)]
    results = [match(out, name, engine, mode, minimum, rounds) for name, mode, minimum, rounds in cases]
    records = [f"{name}-{trial}.ki2" for name, _, _, rounds in cases for trial in range(rounds)]
    return dict(results=results, required=["resolution.json", *(name + ".json" for name, *_ in cases), *records])
