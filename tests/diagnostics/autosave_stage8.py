"""Run the Stage 8 integration and performance checks with temporary output."""

import argparse
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from functools import wraps
import gc
import io
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from threading import Event, enumerate as threads
from time import monotonic, perf_counter, sleep
import tracemalloc
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtWidgets import QApplication

from rules_stage7_mock import Trial
from stage4_runtime import same_process
from test_ki2_reader import artificial_document, cycle_document, standard_document
from source.controller.end_settings import Adjudication
from source.controller.match_controller import EndReason, MatchOutcome, MatchResult
from source.core.move import Move
from source.engine.search_limits import SearchMode, SearchSettings
from source.gui.kifu_dialogs import SaveChoice
from source.gui.kifu_save_worker import save_autosave
from source.gui.main_window import MainWindow
from source.kifu import ki2_writer as writer
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_diagnostics import Ki2SaveError, Ki2SaveErrorKind as Error
from source.kifu.ki2_reader import load_ki2, parse_ki2
from source.kifu.model import ClockSampleKind, PlayerKind


def until(app, predicate, timeout=20):
    deadline = monotonic() + timeout
    while not predicate() and monotonic() < deadline:
        app.processEvents()
        sleep(.002)
    assert predicate(), "Qt処理が時間内に完了しませんでした。"


def close(window, mode):
    with (patch.object(window.file_actions.dialogs, "choose_exit", return_value=mode),
          patch.object(window.file_actions.dialogs, "confirm", return_value=True)):
        window.close()


def new_window(root):
    window = MainWindow(kifu_settings=QSettings(str(root / "diagnostic.ini"), QSettings.Format.IniFormat))
    window.show()
    return window


def verify_file(path, captured):
    loaded = load_ki2(path)
    assert loaded.record == captured.record, path.name
    assert loaded.facts.final_position_key == captured.position_key, path.name


def queue_totals(saves):
    pending = saves.auto_running + saves.auto_waiting
    assert saves.accepted == saves.succeeded + saves.failed + saves.cancelled + pending
    return dict(accepted=saves.accepted, duplicate=saves.duplicates, unaccepted=saves.unaccepted,
                saved=saves.succeeded, failed=saves.failed, cancelled=saves.cancelled, pending=pending,
                retries=saves.retries)


def recovery(app, window, root, processes=None):
    until(app, lambda: not any(thread.name.startswith("ki2-save") for thread in threads()))
    pids = processes or {}
    leftovers = dict(temp=len(list(root.rglob("*.tmp"))),
                     workers=sum(thread.name.startswith("ki2-save") for thread in threads()),
                     engines=sum(bool(same_process(pid, created)) for pid, created in pids.items()))
    assert not any(leftovers.values())
    assert not window.controller._engines
    return leftovers


def series(app, root):
    trial = Trial()
    Trial.setUpClass()
    captures = []
    outputs = {}
    endings = []
    opts = AutosaveSettings(True, root)
    started = perf_counter()
    try:
        processes = trial.tracked()
        window, game, logs = trial.start_gui_match(
            "repetition", "repetition", time_mode="main_time", automatic_restart=True,
            restart_limit=100, repetition_adjudication=Adjudication.SWAP,
            black_name="A", white_name="B", black_main_time_min=2, white_main_time_min=5,
            black_search_settings=SearchSettings(SearchMode.NODES, 12000),
            white_search_settings=SearchSettings(SearchMode.MOVETIME, 300), autosave=opts,
        )
        match = game.match_controller
        saves = window.file_actions.saves
        original_end = match.on_game_over

        def end(value):
            assert value == "draw" and match.result.reason is EndReason.REPETITION
            endings.append((game._series_id, match.match_id))
            original_end(value)

        def accept(event):
            captures.append(event)
            assert saves.submit_auto(event)

        match.on_game_over = end
        game._on_autosave = accept
        saves.auto_saved.connect(lambda event, result: outputs.update({event.key: result.destination}))
        peaks = []
        saves.changed.connect(lambda: peaks.append(saves.normal_count))
        until(app, lambda: len(endings) == 101 and not game.rematch_pending and not game._engines and not saves.busy, 180)
        elapsed = perf_counter() - started
        assert game._automatic_restarts == 100 and "上限" in game._status_text
        assert len(set(endings)) == len(outputs) == 101
        assert list(outputs) == endings == [event.key for event in captures]
        assert [item.captured_record for item in game.finished_matches] == [event.captured for event in captures[:-1]]
        for index, event in enumerate(captures):
            old = event.captured.record
            assert old.plies == 16 and event.game_number == index + 1
            names = ("A", "B") if index % 2 == 0 else ("B", "A")
            assert (old.black.name, old.white.name) == names
            assert all(side.kind is PlayerKind.AI and side.engine is not None for side in (old.black, old.white))
            assert (old.black.search.value, old.white.search.value) == ((12000, 300) if index % 2 == 0 else (300, 12000))
            assert old.metadata.clock_settings.main.black_ms == (120_000 if index % 2 == 0 else 300_000)
            assert old.metadata.clock_snapshot.kind is ClockSampleKind.END
            assert old.result.reason.value == "repetition" and old.result.adjudication.value == "swap"
            verify_file(outputs[event.key], event.captured)
        for seat in ("black", "white"):
            assert logs.count(f"[{seat}] > gameover draw") == logs.count(f"[{seat}] > quit") == 101
        totals = queue_totals(saves)
        files = len(list(root.glob("*.ki2")))
        assert files == totals["accepted"] == totals["saved"] == 101
        assert not any(totals[key] for key in ("failed", "pending", "cancelled", "unaccepted", "duplicate"))
        close(window, "wait")
        until(app, lambda: not window.isVisible())
        return dict(unique=101, eligible=101, excluded=0, files=files, reloaded=files, matched=files,
                    peak=max(peaks), wall_seconds=round(elapsed, 3), distinct_engine_pids=len(processes),
                    engine_quits=sum("> quit" in line for line in logs),
                    **totals, **recovery(app, window, root, processes))
    finally:
        with ExitStack() as cleanups:
            for callback, args, kwargs in trial._cleanups:
                cleanups.callback(callback, *args, **kwargs)


def mixed(app, root):
    window = new_window(root)
    game = window.controller
    match = game.match_controller
    io_actions = window.file_actions
    saves = io_actions.saves
    default = AutosaveSettings(True, root, interrupted=True)
    initial = parse_ki2(standard_document()).record.initial_position
    seen, endings, outputs, manuals = [], [], {}, {}
    peak = 0
    original_end = match.on_game_over
    first = Event()
    release = Event()
    retry_dir = root / "retry"
    retry_dir.mkdir()

    def accept(event):
        nonlocal peak
        seen.append(event)
        saves.submit_auto(event)
        peak = max(peak, saves.normal_count)

    def end(value):
        if match.position.phase == "対局":
            endings.append((game._series_id, match.match_id))
        original_end(value)

    def delayed(event, directory, **kwargs):
        if event is seen[0]:
            first.set()
            assert release.wait(10)
        sleep(.016)
        if event.key[1] % 11 == 0 and directory != retry_dir and not event.closing:
            raise Ki2SaveError(Error.TEMP_CREATE, "write", "模擬の保存先障害")
        return save_autosave(event, directory, **kwargs)

    def start(number, options=default):
        game._request_new_game({"autosave": options, "black_name": f"試行{number}", "white_name": "後手"},
                               initial.to_position())

    def terminate(number):
        start(number)
        assert game.resign(game.human_turn_to_resign())

    def manual(batch):
        file = root / f"manual-{batch}.ki2"
        manuals[file] = game.capture_game_record()
        with patch.object(io_actions.dialogs, "choose_save",
                          return_value=SaveChoice(str(file), writer.Ki2OutputFormat.ENRICHED)):
            assert io_actions.save()

    game._on_autosave = accept
    match.on_game_over = end
    saves.auto_saved.connect(lambda event, result: outputs.update({result.destination: event.captured}))
    try:
        with patch("source.gui.kifu_save_worker.save_autosave", delayed):
            start("除外", replace(default, enabled=False))
            assert game.resign(game.human_turn_to_resign())
            terminate(0)
            until(app, first.is_set)
            for number in range(1, 12):
                terminate(number)
            manual(0)
            assert saves.unaccepted == 4
            release.set()
            until(app, lambda: not saves.busy)
            for batch in range(1, 8):
                for number in range(12 + (batch - 1) * 8, 12 + batch * 8):
                    terminate(number)
                manual(batch)
                until(app, lambda: not saves.busy)
                if batch == 3 and saves.retryable:
                    assert saves.retry(next(iter(saves.retryable)), retry_dir)
                    until(app, lambda: not saves.busy)
            start("終了")
            close(window, "wait")
            until(app, lambda: window.exit_save_review)
            assert seen[-1].closing and seen[-1].captured.record.result.reason.value == "interrupted"
            close(window, "cancel")
            until(app, lambda: not window.isVisible())
        totals = queue_totals(saves)
        assert len(set(endings)) == len(endings) == len(seen) + 1
        assert len(seen) == totals["accepted"] + totals["unaccepted"]
        assert totals["unaccepted"] == 4 and totals["failed"] > 0 and totals["retries"] == 1
        assert totals["saved"] == len(outputs) and totals["pending"] == 0
        files = len(list(root.rglob("*.ki2")))
        for path, captured in (outputs | manuals).items():
            verify_file(path, captured)
        assert files == len(outputs) + len(manuals)
        return dict(unique=len(endings), eligible=len(seen), excluded=1, peak=peak, manual=len(manuals),
                    files=files, reloaded=files, matched=files, **totals, **recovery(app, window, root))
    finally:
        release.set()
        if window.isVisible():
            close(window, "cancel")
            until(app, lambda: not window.isVisible())


def performance(app, root):
    window = new_window(root)
    game = window.controller
    match = game.match_controller
    saves = window.file_actions.saves
    opts = AutosaveSettings(True, root)
    regular = parse_ki2(cycle_document(4)).record
    heavy = parse_ki2(artificial_document({}, moves="▲５六玉 △２一玉 ▲６六玉 △１一玉")).record
    heartbeat = QTimer()
    heartbeat.setTimerType(Qt.TimerType.PreciseTimer)
    heartbeat.setInterval(16)
    ticks = []
    heartbeat.timeout.connect(lambda: ticks.append(perf_counter()))
    marks = {}

    def start(length, heavy_input=False, enabled=True, *, owner=game, **settings):
        data = heavy if heavy_input else regular
        owner._request_new_game({"autosave": replace(opts, enabled=enabled), "black_name": "計測先手",
                                 "white_name": "計測後手", **settings}, data.initial_position.to_position(keep_undo=False))
        for index in range(length):
            ply = data.moves[index % 4]
            assert owner.position.do_move(Move(ply.from_square, ply.to_square))

    def timed(name, target):
        @wraps(target)
        def call(*args, **kwargs):
            before = perf_counter()
            marks[name + "_start"] = before
            try:
                return target(*args, **kwargs)
            finally:
                marks[name] = 1000 * (perf_counter() - before)
        return call

    def end(owner=game):
        owner.match_controller._end_game(MatchResult(MatchOutcome.WHITE_WIN, EndReason.RESIGNATION, "black"))

    def run(length, many):
        values = []
        for enabled in (False, True):
            rows = []
            for _ in range(3):
                start(length, many, enabled)
                marks.clear()
                ticks.clear()
                heartbeat.start()
                until(app, lambda: len(ticks) > 0)
                began = perf_counter()
                end()
                terminal_call = 1000 * (perf_counter() - began)
                until(app, lambda: not saves.busy)
                until(app, lambda: perf_counter() > began + .04 and ticks[-1] > began + .02)
                heartbeat.stop()
                rows.append(dict(
                    terminal=terminal_call,
                    terminal_to_capture=1000 * (marks["capture_start"] - began) + marks["capture"] if enabled else 0,
                    capture=marks.get("capture", 0), admit=marks.get("admit", 0),
                    wait=1000 * (marks["worker_start"] - marks["admit_start"]) if enabled else 0,
                    render=marks.get("render", 0), io=marks.get("io", 0), save=marks.get("worker", 0),
                    qt_interval=max((1000 * (b - a) for a, b in zip(ticks, ticks[1:])), default=0),
                ))
            values.append({key: round(median([row[key] for row in rows]), 3) for key in rows[0]})
        return dict(plies=length, many_pieces_in_hand=many, off=values[0], on=values[1])

    results = []
    try:
        with (patch.object(game, "_capture_record", timed("capture", game._capture_record)),
              patch.object(game, "_on_autosave", timed("admit", saves.submit_auto)),
              patch("source.gui.kifu_save_worker.save_autosave", timed("worker", save_autosave)),
              patch.object(writer, "render_ki2", timed("render", writer.render_ki2)),
              patch.object(writer, "_publish", timed("io", writer._publish))):
            for n, many in ((0, False), (16, False), (100, False), (1000, False), (5000, False), (5000, True)):
                results.append(run(n, many))

        memory = []
        for length in (16, 1000, 5000):
            sample_window = new_window(root)
            sample_game = sample_window.controller
            sample_saves = sample_window.file_actions.saves
            gc.collect()
            tracemalloc.start()
            base = tracemalloc.get_traced_memory()[0]
            # No Qt dispatch here: measure retained queue payloads independently of I/O.
            for _ in range(8):
                start(length, heavy_input=True, owner=sample_game)
                end(sample_game)
            start(0, enabled=False, owner=sample_game)
            gc.collect()
            current, peak = tracemalloc.get_traced_memory()
            assert sample_saves.normal_count == 8
            close(sample_window, "cancel")
            until(app, lambda: not sample_window.isVisible())
            gc.collect()
            released = tracemalloc.get_traced_memory()[0]
            tracemalloc.stop()
            memory.append(dict(plies=length, depth=8, held_bytes=current - base, peak_bytes=peak - base,
                               after_close_bytes=released - base, queue_after=sample_saves.normal_count))

        impacts = []
        for enabled in (False, True):
            start(1000, heavy_input=True, enabled=enabled)
            end()
            initial = parse_ki2(standard_document()).record.initial_position
            game._request_new_game({"time_mode": "byoyomi", "byoyomi_ms": 450, "lose_on_time": True},
                                   initial.to_position())
            clock = match.match_clock
            started = clock.turn_started_at
            balances = clock.snapshot_remaining()
            began = perf_counter()
            assert game.submit_human_move(Move("6e", "6d"))
            move_ms = (perf_counter() - began) * 1000
            assert started <= clock.turn_started_at and balances == clock.snapshot_remaining()
            started = clock.turn_started_at
            until(app, match.is_ended)
            assert match.result.reason is EndReason.TIMEOUT
            impacts.append(dict(enabled=enabled, move_ms=round(move_ms, 3),
                                timeout_observed_ms=round((monotonic() - started) * 1000, 3),
                                autosave_still_pending=saves.busy))
            until(app, lambda: not saves.busy, 40)

        start(5000, heavy_input=True)
        end()
        until(app, lambda: saves.worker.busy)
        began = perf_counter()
        close(window, "cancel")
        until(app, lambda: not window.isVisible())
        cancel_ms = (perf_counter() - began) * 1000
        return dict(timings=results, memory=memory, impact=impacts, cancellation_and_exit_ms=round(cancel_ms, 3),
                    statuses=queue_totals(saves), **recovery(app, window, root))
    finally:
        heartbeat.stop()
        if window.isVisible():
            close(window, "cancel")
            until(app, lambda: not window.isVisible())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("series", "mixed", "performance"))
    args = parser.parse_args()
    app = QApplication.instance() or QApplication([])
    with TemporaryDirectory() as temp:
        root = Path(temp)
        with redirect_stdout(io.StringIO()):
            result = {"series": series, "mixed": mixed, "performance": performance}[args.mode](app, root)
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
