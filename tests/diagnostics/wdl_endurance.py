"""Run serial C0001 endurance comparisons through the production match dialog."""

import argparse
from collections import Counter
from contextlib import ExitStack
import gc
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from statistics import median
from tempfile import TemporaryDirectory
from threading import enumerate as python_threads
from time import perf_counter
from unittest.mock import patch

from real_wdl_gui import MatchTransport, QApplication, MainWindow, QSettings, QTimer, inspect_trace, is_running, require
from stage4_runtime import process_memory, thread_counts
from qt_test_support import destroy_main_window

from PySide6.QtCore import Qt

from source.controller.match_clock import MatchClock
from source.engine.search_limits import SearchMode
from source.engine.usi_parser import USIParser
from source.gui.evaluation_graph import EvaluationCanvas
from source.gui.kifu_dialogs import SaveChoice
from source.kifu.autosave import AutosaveSettings
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat


MODEL = "exp-m5500k-selfplay-12k-pv1-placement-r1"
PREFIX = ("R*1f", "S*3a", "K*4f", "K*5a")
PID = os.getpid()
PARSE_INFO = USIParser.parse_info


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def verify_package(root):
    manifest = json.loads((root / "manifest.json").read_bytes())
    actual = {}
    for name, expected in manifest["files"].items():
        data = (root / name).read_bytes()
        actual[name] = {"bytes": len(data), "sha256": sha256(data).hexdigest()}
        assert all(expected[k] == actual[name][k] for k in actual[name]), name
    actual["manifest.json"] = {"sha256": sha256((root / "manifest.json").read_bytes()).hexdigest()}
    return actual


def stats(values):
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    return {"n": len(ordered), "median_ms": round(median(ordered), 4),
            "p95_ms": round(ordered[int(.95 * (len(ordered) - 1))], 4),
            "p99_ms": round(ordered[int(.99 * (len(ordered) - 1))], 4), "max_ms": round(ordered[-1], 4)}


def observe(function, samples):
    def measured(*args, **kwargs):
        begin = perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            samples.append((perf_counter() - begin) * 1000)
    return measured


class Condition:
    def __init__(self, window, package, records, output, consent):
        self.window, self.package, self.records, self.output, self.consent = window, package, records, output, consent
        self.game = window.controller
        self.match = self.game.match_controller
        self.panel = window.search_panel
        self.saves = window.file_actions.saves
        self.saves.auto_saved.connect(self.saved)
        self.autosaves = AutosaveSettings(True, records, interrupted=True)
        self.totals, self.outcomes = Counter(), Counter()
        self.metrics = {name: [] for name in ("qt_heartbeat", "clock_timer", "go_bestmove", "bestmove_commit",
                                             "parser", "draw", "wdl_draw", "clock_settle", "autosave_reload")}
        self.trace, self.commits, self.captures, self.outputs = [], [], {}, {}
        self.gui_ticks, self.live_pids, self.engines_cpu = {}, set(), {}
        self.started = perf_counter()
        self.phase = "startup"
        self.heartbeat = QTimer(window, interval=20)
        self.heartbeat.setTimerType(Qt.TimerType.PreciseTimer)
        self.heartbeat.timeout.connect(lambda: self.tick("qt_heartbeat"))
        self.window.clock_timer.timeout.connect(lambda: self.tick("clock_timer"))
        self.monitor = QTimer(window, interval=2000)
        self.monitor.timeout.connect(self.sample)
        self.log = (output / "games.jsonl").open("w", encoding="utf-8")
        self.sampling = (output / "memory.jsonl").open("w", encoding="utf-8")

    def tick(self, key):
        now = perf_counter()
        previous = self.gui_ticks.get(key)
        self.gui_ticks[key] = now
        if previous is not None:
            self.metrics[key].append((now - previous) * 1000)

    def sample(self):
        pids = tuple(self.live_pids)
        engines = {}
        for pid in pids:
            if (info := process_memory(pid)) is not None:
                self.engines_cpu[info["created_100ns"]] = info["cpu_100ns"]
                engines[str(pid)] = info
        entry = {"s": round(perf_counter() - self.started, 3), "phase": self.phase,
                 "gui": process_memory(PID), "engines": engines, "threads": thread_counts((PID, *pids))}
        self.sampling.write(json.dumps(entry) + "\n")
        self.sampling.flush()

    def saved(self, event, result):
        assert event.key not in self.outputs, event.key
        self.outputs[event.key] = result.destination

    def install(self, stack):
        original_wire = MatchTransport._wire
        original_save, original_move = self.game._on_autosave, self.match.on_move_played

        def wire(transport, direction, line, clock_ns):
            pid = transport.process_id
            if direction == ">" and line == "usi":
                self.live_pids.add(pid)
            elif direction == ">" and line == "quit" and (info := process_memory(pid)) is not None:
                self.engines_cpu[info["created_100ns"]] = info["cpu_100ns"]
            if direction in ("<", ">"):
                self.trace.append((clock_ns / 1e9, transport.side, pid, direction, line))
            original_wire(transport, direction, line, clock_ns)

        def save(event):
            assert event.key not in self.captures
            self.captures[event.key] = event.captured
            return original_save(event)

        def move_played(side, move):
            remaining = self.match.match_clock.snapshot_remaining()
            self.commits.append((perf_counter(), side, move, remaining))
            return original_move(side, move)

        stack.enter_context(patch.object(MatchTransport, "_wire", wire))
        stack.enter_context(patch.object(self.game, "_on_autosave", save))
        stack.enter_context(patch.object(self.match, "on_move_played", move_played))
        stack.enter_context(patch.object(USIParser, "parse_info",
                                          staticmethod(observe(USIParser.parse_info, self.metrics["parser"]))))
        stack.enter_context(patch.object(EvaluationCanvas, "_render",
                                          observe(EvaluationCanvas._render, self.metrics["draw"])))
        stack.enter_context(patch.object(EvaluationCanvas, "_draw_win_rates",
                                          observe(EvaluationCanvas._draw_win_rates, self.metrics["wdl_draw"])))
        stack.enter_context(patch.object(MatchClock, "finish_turn",
                                          observe(MatchClock.finish_turn, self.metrics["clock_settle"])))

    def new_game(self):
        dialog = self.window.match_setting_dialog
        exe = self.package / "RokuRokuShogi-WDL-Experimental.exe"
        consent_path = []

        def apply():
            assert not dialog.experimental_wdl_check.isChecked()
            assert not dialog.experimental_preset_check.isChecked()
            consent_path.append("dialog-reset-off")
            dialog.set_experimental_manifest(self.package / "manifest.json")
            dialog.experimental_preset_check.click()
            assert dialog.experimental_preset_check.isChecked() and not dialog.experimental_wdl_check.isChecked()
            if self.consent:
                dialog.experimental_wdl_check.click()
                assert dialog.experimental_wdl_check.isChecked()
                consent_path.append("consent-checkbox-clicked")
            clock = dialog.time_settings.mode_combo
            clock.setCurrentIndex(clock.findData("none"))
            dialog.show_game_result_check.setChecked(False)
            dialog.load_ai_move_min_ms(0)
            dialog.load_autosave_settings(self.autosaves)
            for combo in (dialog.black_engine_combo, dialog.white_engine_combo):
                combo.setCurrentText(str(exe))
            _, mode, inputs = dialog._search_rows["common"]
            mode.setCurrentIndex(mode.findData(SearchMode.NODES))
            inputs[SearchMode.NODES].setText("12000")
            dialog.setResult(0)
            dialog.accept()
            require(lambda: dialog.result() == 1, f"設定の確定: {dialog.experimental_wdl_note.text()}")
            return dialog.result()

        before = self.match.match_id
        with patch.object(dialog, "exec", apply):
            self.window._on_match_clicked()
        assert before != self.match.match_id
        assert not dialog.experimental_wdl_check.isChecked() and not dialog.experimental_preset_check.isChecked()
        consent_path.append("dialog-finally-reset-off")
        return consent_path

    def graph_checks(self, terminal=False):
        if not self.panel.isVisible():
            self.window.search_info_action.trigger()
        self.panel.expand.setChecked(True)
        self.panel.tabs.setCurrentIndex(1)
        self.panel.graph_mode.setCurrentIndex(1)
        self.panel.enlarge.click()
        graph = self.panel._expanded_graph
        graph.canvas.grab()
        data = graph.canvas.data
        assert graph.canvas.data is self.panel.graph.canvas.data
        point = next((p for p in data.history.points if p.context.position.side_to_move == "white"), None)
        if point is not None:
            graph._show_point(point)
            assert f"先手の勝率 {point.wdl.win / 10:.1f}%" in graph.details.text()
        self.panel.graph_mode.setCurrentIndex(2)
        assert self.panel._expanded_mode.currentIndex() == 2
        assert graph.canvas.data.history is data.history
        graph.canvas.grab()
        if point is not None:
            assert graph.canvas.selected_point is point
            assert f"後手AI自身の勝率 {point.wdl.loss / 10:.1f}%" in graph.details.text()
            assert f"引き分け確率 {point.wdl.draw / 10:.1f}%" in graph.details.text()
            self.totals["white_display_checks"] += 1
        self.panel._expanded_mode.setCurrentIndex(0)
        assert self.panel.graph_mode.currentIndex() == 0
        graph.canvas.grab()
        if point is not None:
            assert graph.canvas.selected_point.context is point.context
        self.panel.graph_mode.setCurrentIndex(1)
        graph.canvas.grab()
        if point is not None:
            assert graph.canvas.selected_point is point
        self.panel._dialog.close()
        self.totals["ended_graph_cycles" if terminal else "live_graph_cycles"] += 1

    def finish_game(self, consent_path, players):
        match, saves = self.match, self.saves
        result = match.result
        moves = tuple(move.to_usi() for move in match.position.move_history)
        assert moves[:4] == PREFIX and len(moves) == len(self.commits)
        assert self.game._experimental_check.approved, self.game.experimental_wdl_status()
        assert match.match_clock.time_mode == "none"
        assert all(clock == {"black": 0, "white": 0} for _, _, _, clock in self.commits), self.commits[:1]
        evaluations = {p.context.confirmed_plies: p for p in self.game.evaluation_history().points}
        points = self.game.win_rate_history().points
        turns, trials, _ = inspect_trace(self.trace, points, {p.context.search_id: p for p in evaluations.values()},
                                        self.consent, full=True)
        assert [row["root"] for row in turns[:len(moves)]] == list(range(len(moves)))
        assert sum(direction == "<" and f" {MODEL} " in line for _, _, _, direction, line in self.trace) == len(trials)
        trial_roots = {row["root"] for row in trials}
        accepted = {p.ply for p in points if p.wdl.experimental is not None}
        assert len(accepted) == sum(p.wdl.experimental is not None for p in points)
        assert accepted == trial_roots
        assert not accepted.difference(range(4, 12))
        assert all(p.context.match_id == match.match_id for p in (*points, *evaluations.values()))
        assert len(evaluations) == len(self.game.evaluation_history().points)
        self.metrics["go_bestmove"].extend(row["ms"] for row in turns)
        replied_at = [stamp for stamp, _, _, direction, line in self.trace
                      if direction == "<" and line.startswith("bestmove ")]
        for root, (committed_at, side, move, _) in enumerate(self.commits):
            row = turns[root]
            assert side == row["side"] and move.to_usi() == moves[root]
            assert committed_at >= replied_at[root]
            self.metrics["bestmove_commit"].append((committed_at - replied_at[root]) * 1000)
            engine_move = row["bestmove"].split()[1]
            assert root < len(PREFIX) or engine_move == moves[root]
            info = PARSE_INFO(row.get("last_info", "").removeprefix("info "))
            if root < len(PREFIX) and engine_move != moves[root] and root not in evaluations:
                self.totals["evaluation_prefix_override"] += 1
            elif root not in evaluations:
                self.totals["unexpected_evaluation_missing"] += 1
            else:
                assert evaluations[root].move == move
                if info is not None and info.score is not None:
                    assert evaluations[root].raw_score == info.score

        key = self.game._series_id, match.match_id
        require(lambda: not self.game._engines and not saves.busy, "局終了後の回収")
        assert all(not player.is_busy for player in players)
        require(lambda: not any(is_running(pid) for pid in self.live_pids), "エンジンPID回収")
        assert len(self.live_pids) == 2
        self.totals["pids_reaped"] += len(self.live_pids)
        self.live_pids.clear()
        path = self.outputs.pop(key)
        captured = self.captures.pop(key)
        now = perf_counter()
        loaded = load_ki2(path)
        self.metrics["autosave_reload"].append((perf_counter() - now) * 1000)
        assert loaded.record == captured.record and loaded.facts.final_position_key == captured.position_key, path
        assert tuple(move.to_usi() for move in loaded.record.moves) == moves[12:]
        assert tuple(move.to_move().to_usi() for move in loaded.record.placement.moves) == moves[:12]
        phase_search = loaded.record.metadata.phase_search
        assert phase_search.preset_id == "C0001"
        assert tuple(move.to_move().to_usi() for move in phase_search.prescribed_opening.moves) == PREFIX
        assert loaded.record.black.search is None and loaded.record.white.search is None
        limits = {}
        for side in ("black", "white"):
            seat = getattr(phase_search, side)
            assert seat.placement.mode is seat.match.mode is SearchMode.NODES
            limits[side] = {"placement": seat.placement.value, "match": seat.match.value}
        for row in turns:
            phase = "placement" if row["root"] < 12 else "match"
            assert row["go"] == f"go nodes {limits[row['side']][phase]}", row
        self.totals["search_metadata_verified"] += 1
        self.totals["autosaves_verified"] += 1
        if not self.totals["games"]:
            shutil.copy2(path, self.output / "verified-autosave.ki2")
            manual = self.output / "verified-manual.ki2"
            with patch.object(self.window.file_actions.dialogs, "choose_save",
                              return_value=SaveChoice(str(manual), Ki2OutputFormat.ENRICHED)):
                assert self.window.file_actions.save()
            require(lambda: not self.saves.busy, "手動保存")
            assert load_ki2(manual).record == loaded.record
            self.totals["manual_save_verified"] += 1
        path.unlink()
        self.totals["plies"] += len(moves)
        self.totals["games"] += 1
        eligible = sum(4 <= row["root"] <= 11 for row in turns)
        self.totals["eligible"] += eligible
        self.totals["emitted"] += len(trials)
        self.totals["accepted"] += len(accepted)
        self.totals["evaluation_points"] += len(evaluations)
        self.totals["missing"] += eligible - len(accepted)
        outcome = result.outcome.value or "no_outcome"
        self.outcomes[f"{outcome}/{result.reason.value}"] += 1
        assert result.reason.value in ("checkmate", "repetition", "perpetual_check", "resignation", "interrupted"), result
        entry = {"match_id": match.match_id, "consent": consent_path, "plies": len(moves), "result": str(result),
                 "trial_roots": sorted(trial_roots), "wdl": [(p.ply, p.wdl.win, p.wdl.draw, p.wdl.loss) for p in points],
                 "autosave_verified": True, "stored_search_limits": limits,
                 "boundary_go": [{k: row[k] for k in ("side", "root", "go")} for row in turns if 10 <= row["root"] <= 13],
                 "pids": sorted({row["pid"] for row in turns})}
        self.log.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.log.flush()

    def run(self, seconds, min_games):
        self.sample()
        self.heartbeat.start()
        self.monitor.start()
        self.phase = "steady"
        latest_progress = self.started
        try:
            with ExitStack() as stack:
                self.install(stack)
                while self.totals["games"] < min_games or perf_counter() - self.started < seconds:
                    self.trace.clear()
                    self.commits.clear()
                    consent_path = self.new_game()
                    players = tuple(self.game._engines.values())
                    assert len(players) == 2
                    require(lambda: self.match.is_ended() or len(self.commits) >= 14, "配置と通常対局")
                    if not self.match.is_ended():
                        self.graph_checks()
                        self.window.search_info_action.trigger()
                        self.totals["graph_hidden"] += 1
                    require(self.match.is_ended, "自然終局", seconds=120)
                    self.graph_checks(terminal=True)
                    self.finish_game(consent_path, players)
                    if perf_counter() - latest_progress >= 30:
                        latest_progress = perf_counter()
                        print(f"{self.output.name} elapsed={latest_progress - self.started:.1f}s "
                              f"games={self.totals['games']} plies={self.totals['plies']}", flush=True)
        finally:
            self.sample()
            self.phase = "cleanup"
            self.monitor.stop()
            self.heartbeat.stop()
            if not self.match.is_ended():
                self.game.interrupt_match()
            self.window.close()
            require(lambda: not self.window.isVisible() and not self.game._engines and not self.saves.busy, "アプリ終了")
            require(lambda: not any(timer.isActive() for timer in self.window.findChildren(QTimer)),
                    "終了後のタイマー回収")
            gc.collect()
            self.sample()
            self.log.close()
            self.sampling.close()
        assert not any((self.captures, self.outputs, self.live_pids, tuple(self.records.iterdir())))
        timers = [timer.objectName() or type(timer.parent()).__name__
                  for timer in self.window.findChildren(QTimer) if timer.isActive()]
        workers = [t.name for t in python_threads() if t.name.startswith(("ki2-save", "pv-notation", "autosave-", "usi-"))]
        assert not timers and not workers, (timers, workers)
        assert self.totals["unexpected_evaluation_missing"] == 0, self.totals
        summary = {"seconds": round(perf_counter() - self.started, 3), "requested_seconds": seconds,
                   "requested_games": min_games,
                   "consent": self.consent, "totals": dict(self.totals), "outcomes": dict(self.outcomes),
                   "timings": {key: stats(values) for key, values in self.metrics.items()},
                   "engine_cpu_seconds": round(sum(self.engines_cpu.values()) / 10_000_000, 3),
                   "clock_mode": "none", "remaining_timers": timers, "remaining_workers": workers,
                   "remaining_files": [], "remaining_pids": []}
        write_json(self.output / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("distribution", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seconds", type=float, default=1800)
    parser.add_argument("--min-games", type=int, default=1)
    parser.add_argument("--conditions", nargs="+", choices=("A", "B"), default=("A", "B"))
    args = parser.parse_args()
    if args.seconds < 0 or args.min_games < 1:
        parser.error("seconds must be nonnegative and min-games must be positive")
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    args.output.mkdir(parents=True, exist_ok=True)
    hashes = verify_package(args.distribution)
    write_json(args.output / "package.json", hashes)
    for name in args.conditions:
        output = args.output / name
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix=f"roku-wdl-endurance-{name}-") as temporary:
            root = Path(temporary)
            package = root / "package"
            shutil.copytree(args.distribution, package)
            assert verify_package(package) == hashes
            records = root / "autosaves"
            records.mkdir()
            window = MainWindow(kifu_settings=QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat))
            window.resize(1120, 870)
            window.show()
            Condition(window, package, records, output, name == "B").run(args.seconds, args.min_games)
            destroy_main_window(window)
            assert not app.allWidgets(), "Remaining WDL verification widgets"
        assert not root.exists()
    assert verify_package(args.distribution) == hashes


if __name__ == "__main__":
    main()
