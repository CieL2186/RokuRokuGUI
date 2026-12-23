"""Exercise the Stage 3 distribution on Windows using a disposable copy."""

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from source.controller.match_controller import GameState
from source.engine.ai_worker import AIWorker
from source.engine.experimental_wdl import load_experimental_manifest
from source.engine.search_limits import SearchMode, SearchSettings
from source.gui.main_window import MainWindow
from qt_test_support import wait_for_qt
from test_analysis_gui import analysis_palette


class Memory(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in (
            "peak_working_set", "working_set", "peak_paged_pool", "paged_pool",
            "peak_nonpaged_pool", "nonpaged_pool", "pagefile", "peak_pagefile", "private_bytes",
        )
    ]


def private_mib(pid):
    process = ctypes.windll.kernel32
    process.OpenProcess.restype = wintypes.HANDLE
    handle = process.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        counters = Memory()
        if ctypes.windll.psapi.GetProcessMemoryInfo(wintypes.HANDLE(handle), ctypes.byref(counters), ctypes.sizeof(counters)):
            return round(counters.private_bytes / 2**20, 2)
        return None
    finally:
        process.CloseHandle(wintypes.HANDLE(handle))


def is_running(pid):
    process = ctypes.windll.kernel32
    process.OpenProcess.restype = wintypes.HANDLE
    handle = process.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(process.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code))) and code.value == 259
    finally:
        process.CloseHandle(wintypes.HANDLE(handle))


def require(predicate, message, seconds=15):
    if not wait_for_qt(predicate, seconds=seconds):
        raise AssertionError(message)


def inspect_trace(trace, points, evaluations, consent, full):
    turns, requests, handshake = [], {}, {}
    for when, side, pid, direction, line in trace:
        init = handshake.setdefault(side, [])
        if not any(item == "readyok" for item in init):
            init.append(line)
        if direction == ">" and line.startswith("position "):
            _, separator, moves = line.partition(" moves ")
            root = len(moves.split()) if separator else 0
            requests[side] = {"root": root, "pid": pid}
            if root >= 4:
                assert moves.split()[:4] == ["R*1f", "S*3a", "K*4f", "K*5a"]
        elif direction == ">" and line.startswith("go "):
            turn = requests[side]
            turn.update(go=line, sent=when)
            assert line == ("go nodes 12000" if turn["root"] < 12 else "go nodes 50000")
        elif direction == "<" and line.startswith("info rrwdl"):
            raise AssertionError(line)
        elif direction == "<" and line.startswith("info "):
            if side in requests:
                requests[side]["last_info"] = line
        elif direction == "<" and line.startswith("bestmove ") and side in requests:
            turn = requests.pop(side)
            turn.update(side=side, ms=round((when - turn.pop("sent")) * 1000, 3), bestmove=line)
            turns.append(turn)
    for side, init in handshake.items():
        show = init.index("setoption name RokuRokuShowWDL value true")
        assert init.index("usiok") < show < init.index("isready")
        allow = "setoption name RokuRokuAllowExperimentalWDL value true"
        if consent:
            assert show < init.index(allow) < init.index("isready")
        else:
            assert allow not in init
        assert len({row["pid"] for row in turns if row["side"] == side}) == 1
    if full:
        assert [row["root"] for row in turns[:13]] == list(range(13))
    trials = [row for row in turns if " rrwdl " in row.get("last_info", "") and
              " exp-m5500k-selfplay-" in row["last_info"]]
    assert not trials or consent
    assert all(4 <= row["root"] <= 11 for row in trials)
    for point in points:
        if not point.wdl.experimental:
            continue
        row, = [row for row in trials if row["root"] == point.ply]
        info = row["last_info"].split()
        idx = info.index("rrwdl")
        raw = tuple(map(int, info[idx + 4:idx + 7]))
        assert info[idx + 7] == "pv"
        assert row["bestmove"].split()[1] == info[info.index("pv") + 1] == point.move.to_usi()
        assert (point.wdl.win, point.wdl.draw, point.wdl.loss) == (raw if row["side"] == "black" else raw[::-1])
        assert int(info[info.index("depth") + 1]) == point.depth
        evaluation = evaluations[point.context.search_id]
        assert evaluation.context == point.context
        assert evaluation.raw_score.token == info[info.index("score") + 2]
    return turns, trials, handshake


def capture_graph_modes(panel, output, points):
    panel.tabs.setCurrentIndex(1)
    panel.graph_mode.setCurrentIndex(1)
    panel.enlarge.click()
    graph = panel._expanded_graph
    selected = next(point for point in points if point.context.position.side_to_move == "white")
    graph.canvas.grab()
    hit = next(location for location, point in graph.canvas._hits if point is selected)
    QTest.mouseClick(graph.canvas, Qt.MouseButton.LeftButton, pos=hit.toPoint())
    assert "試験的推定" in graph.details.text()
    assert f"先手の勝率 {selected.wdl.win / 10:.1f}%" in graph.details.text()
    assert f"引き分け確率 {selected.wdl.draw / 10:.1f}%" in graph.details.text()
    history = graph.canvas.data.history

    def save(name):
        QApplication.processEvents()
        assert panel.graph_mode.currentIndex() == panel._expanded_mode.currentIndex()
        assert graph.canvas.selected_point.context is selected.context
        if not panel._dialog.grab().save(str(output / name)):
            raise RuntimeError(name)

    save("expanded-graph.png")
    panel.graph_mode.setCurrentIndex(2)
    assert graph.canvas.data.history is history
    assert f"後手AI自身の勝率 {selected.wdl.loss / 10:.1f}%" in graph.details.text()
    save("own-win-rate-graph.png")
    panel._expanded_mode.setCurrentIndex(0)
    save("evaluation-graph.png")
    panel._dialog.close()


def run(window, engine, manifest, output, consent, *, capture=False, full=False):
    game = window.controller
    match = game.match_controller
    panel = window.search_panel
    engines = []
    trace = []
    original_send, original_receive = AIWorker._send, AIWorker._on_stdout

    def send(worker, line, **kwargs):
        trace.append((perf_counter(), worker.side, worker._process.process_id, ">", line))
        return original_send(worker, line, **kwargs)

    def receive(worker, line):
        trace.append((perf_counter(), worker.side, worker._process.process_id, "<", line))
        return original_receive(worker, line)

    memory = []
    timer = QTimer(window, interval=20)
    gaps = []
    tick = perf_counter()
    before = private_mib(os.getpid())

    def heartbeat():
        nonlocal tick
        now = perf_counter()
        gaps.append(now - tick)
        tick = now
        if len(gaps) % 10 == 0:
            pids = {pid for _, _, pid, direction, line in trace if direction == ">" and line == "isready"}
            memory.append([private_mib(pid) for pid in (os.getpid(), *sorted(pids))])

    timer.timeout.connect(heartbeat)
    settings = {
        "black_player": "AI", "white_player": "AI", "black_engine_path": str(engine), "white_engine_path": str(engine),
        "time_mode": "none", "ai_move_min_ms": 500 if capture else 0, "show_game_result": False,
        "black_search_settings": SearchSettings(SearchMode.DEPTH, 3),
        "white_search_settings": SearchSettings(SearchMode.DEPTH, 3),
    }
    with patch.object(AIWorker, "_send", send), patch.object(AIWorker, "_on_stdout", receive):
        timer.start()
        try:
            game.new_game_from_settings(settings, experimental_manifest=manifest, experimental_consent=consent)
            engines.extend(game._engines.values())
            require(lambda: match.is_ended() or len(match.position.move_history) >= 5, "配置5手に進めない")
            assert game._experimental_check.approved, game.experimental_wdl_status()
            if capture:
                require(lambda: match.state == GameState.WAIT_AI_MOVE and len(match.position.move_history) == 5,
                        "配置6手目の着手反映待ちを取得できない")
                assert game.pause_match()
                assert len(match.position.move_history) == 5
                panel.expand.setChecked(True)
                panel.tabs.setCurrentIndex(0)
                require(lambda: all("変換中" not in editor.toPlainText() for editor in panel.info_texts.values()),
                        "日本語PVの変換が完了しない")
                if not window.grab().save(str(output / "live-panel.png")):
                    raise RuntimeError("live-panel.png")
                assert game.resume_match()
                require(lambda: match.state == GameState.WAIT_AI_MOVE and len(match.position.move_history) == 12,
                        "通常対局0手目の着手反映待ちを取得できない")
                assert game.pause_match()
                points = game.win_rate_history().points
                assert points and any(p.wdl.experimental for p in points)
                capture_graph_modes(panel, output, points)
                assert game.resume_match()
            require(lambda: match.is_ended() or (not full and len(match.position.move_history) >= 20),
                    "通常対局が進まない", seconds=100)
            result = match.result
            points = game.win_rate_history().points
            evaluations = {point.context.search_id: point for point in game.evaluation_history().points}
            assert match.match_clock.time_mode == "none"
        finally:
            if not match.is_ended():
                game.interrupt_match()
            require(lambda: not game._engines and all(not engine.is_busy for engine in engines), "回収未完了")
            timer.stop()
    turns, trials, handshake = inspect_trace(trace, points, evaluations, consent, full)
    pids = {turn["pid"] for turn in turns}
    assert len(pids) == 2 and all(pid > 0 for pid in pids), pids
    require(lambda: all(not is_running(pid) for pid in pids), f"エンジンPIDが残存: {pids}")
    eligible = [row for row in turns if 4 <= row["root"] <= 11]
    assert not consent or trials
    assert not consent or len(trials) == len([point for point in points if point.wdl.experimental])
    report = {
        "plies": len(match.position.move_history), "outcome": str(result), "eligible": len(eligible),
        "received": len(trials), "missing": len(eligible) - len(trials), "sample": trials,
        "first_20_usi_ms_median": round(statistics.median(row["ms"] for row in turns[:20]), 3),
        "max_heartbeat_ms": round(max(gaps, default=0) * 1000, 2),
        "gui_before_private_mib": before,
        "gui_after_private_mib": private_mib(os.getpid()), "sampled_private_mib": memory,
        "workers_reaped": len(engines), "pids_reaped": sorted(pids),
    }
    name = "capture" if capture else "on" if consent else "off"
    (output / f"{name}-usi.json").write_text(json.dumps(
        {"report": report, "handshake": handshake, "turns": turns, "trace": trace}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(name, json.dumps(report, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("distribution", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--theme", choices=("light", "dark"), default="light")
    parser.add_argument("--capture-only", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    app.setStyle("Fusion")
    app.setPalette(analysis_palette(args.theme == "dark"))
    if QFontDatabase.addApplicationFont("C:/Windows/Fonts/meiryo.ttc") >= 0:
        app.setFont(QFont("Meiryo UI", 9))
    with TemporaryDirectory(prefix="roku-real-wdl-") as folder:
        root = Path(folder)
        package = root / "package"
        shutil.copytree(args.distribution, package)
        manifest = load_experimental_manifest(package / "manifest.json")
        exe = package / "RokuRokuShogi-WDL-Experimental.exe"
        window = MainWindow(kifu_settings=QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat))
        window.resize(1120, 870)
        window.show()
        try:
            if not args.capture_only:
                run(window, exe, manifest, args.output, False)
                run(window, exe, manifest, args.output, True, full=True)
            run(window, exe, manifest, args.output, True, capture=True)
        finally:
            window.close()
            require(lambda: not window.isVisible() and not window.controller._engines, "アプリ終了時の回収未完了")


if __name__ == "__main__":
    main()
