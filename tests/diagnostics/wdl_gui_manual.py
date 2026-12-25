"""Open a mock-USI WDL scenario for interactive Windows testing."""

import argparse
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
sys.path[:0] = [str(ROOT), str(TESTS)]

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from qt_test_support import wait_for_qt
from experimental_wdl_support import mock_experimental_manifest
from source.controller.analysis_controller import AnalysisEngine
from source.controller.end_settings import EndSettings
from source.engine.ai_worker import AIWorker
from source.engine.experimental_wdl import load_experimental_manifest
from source.engine.search_info import SearchEngine, SearchInfoAccumulator, SearchUpdate
from source.engine.search_limits import AnalysisSearchMode, AnalysisSearchSettings, SearchMode
from source.engine.usi_parser import EXPERIMENTAL_MODEL_ID, USIParser
from source.gui.ai_move_preferences import store_ai_move_min_ms
from source.gui.main_window import MainWindow
from source.kifu.analysis_session import AnalysisSession
from source.kifu.ki2_writer import Ki2OutputFormat, Ki2SavePlan, save_ki2
from source.kifu.record_analysis import PositionAnalysis, RecordAnalysis, RecordEngineProfile
from source.kifu.record_analysis_file import RecordAnalysisArchive, save_record_analysis
from test_analysis_gui import analysis_palette
from test_analysis_session import context, history_replay
from test_record_analysis import between


FIXTURES = TESTS / "fixtures"


def prepare_experimental_match(window: MainWindow, folder: Path, resources: ExitStack) -> None:
    dialog = window.match_setting_dialog
    clock = dialog.time_settings.mode_combo
    clock.setCurrentIndex(clock.findData("none"))
    for chooser in (dialog.black_engine_combo, dialog.white_engine_combo):
        chooser.setCurrentText(sys._base_executable)
    _, modes, values = dialog._search_rows["common"]
    modes.setCurrentIndex(modes.findData(SearchMode.NODES))
    values[SearchMode.NODES].setText("12000")
    end = EndSettings.from_mapping(dialog._get_end_settings())
    path, arguments, _ = mock_experimental_manifest(folder, end=end)
    store_ai_move_min_ms(window.file_actions.dialogs.settings, 500)

    def worker(side, **kwargs):
        return AIWorker(side, arguments=arguments, **kwargs)

    resources.enter_context(patch("source.controller.game_controller.AIWorker", worker))
    print(f"照合する模擬マニフェスト {path}", flush=True)
    QTimer.singleShot(0, window._on_match_clicked)


def prepare_experimental_archive(window: MainWindow, folder: Path) -> None:
    manifest_file, _, _ = mock_experimental_manifest(folder)
    manifest = load_experimental_manifest(manifest_file)
    kifu = folder / "experimental-sample.ki2"
    replay = history_replay()
    if not kifu.exists():
        save_ki2(Ki2SavePlan(replay.prepared.source, kifu, Ki2OutputFormat.ENRICHED))
    if not window.request_file_replay(kifu) or not wait_for_qt(lambda: window.replay_source() is not None, seconds=8):
        raise RuntimeError("試験WDLの確認用棋譜を開けません。")
    analysis = RecordAnalysis(replay.prepared, between(4, 11),
                              AnalysisSearchSettings(AnalysisSearchMode.NODES, 12_000, 1))
    engine = SearchEngine(1, manifest.identity, Path(sys._base_executable).name, "e" * 32)
    for ply in analysis.plies:
        session = AnalysisSession(history_replay(ply))
        root = context(session)
        tracker = SearchInfoAccumulator(replace(root, engine=engine), wdl_enabled=True, experimental=manifest.source)
        move = analysis.actual_move(ply).to_usi()
        tracker.update(USIParser.parse_info(
            f"depth 8 score cp 100 nodes 12000 rrwdl v1 {EXPERIMENTAL_MODEL_ID} placement 530 100 370 pv {move}"
        ))
        reply = USIParser.parse_bestmove(move)
        analysis.store_result(ply, PositionAnalysis.from_update(SearchUpdate(tracker.snapshot(reply), reply)))
    path = folder / "experimental-sample.analysis.json"
    if not path.exists():
        profile = RecordEngineProfile(engine.executable_name, engine.identity, 1, None, wdl_enabled=True)
        save_record_analysis(path, RecordAnalysisArchive(analysis, profile), None)
    window.show_record_analysis()
    print(f"読み込む試験WDL付きJSON {path}", flush=True)


def open_scenario(window: MainWindow, scenario: str, folder: Path, resources: ExitStack) -> None:
    if scenario == "experimental":
        prepare_experimental_match(window, folder, resources)
        return
    if scenario == "experimental-archive":
        prepare_experimental_archive(window, folder)
        return
    if scenario in ("live", "legacy"):
        mode = "wdl_display" if scenario == "live" else "play"

        def worker(side, **kwargs):
            return AIWorker(side, **kwargs, arguments=("-u", str(FIXTURES / "search_info_engine.py"), mode))

        resources.enter_context(patch("source.controller.game_controller.AIWorker", worker))
        window.controller.new_game_from_settings({
            "black_player": "AI", "white_player": "AI",
            "black_engine_path": sys.executable, "white_engine_path": sys.executable,
            "ai_move_min_ms": 500, "time_mode": "byoyomi", "byoyomi_ms": 10_000,
            "show_game_result": False,
        })
        return

    path = folder / "mock.ki2"
    if not path.exists():
        save_ki2(Ki2SavePlan(history_replay().prepared.source, path, Ki2OutputFormat.ENRICHED))
    if not window.request_file_replay(path) or not wait_for_qt(lambda: window.replay_source() is not None, seconds=8):
        raise RuntimeError("確認用の棋譜を開けません。")

    log, gate = str(folder / "usi.txt"), str(folder / "gate")
    if scenario == "study":
        window.seek_replay(16)
        engine = AnalysisEngine(sys.executable, ("-u", str(FIXTURES / "analysis_gui_engine.py"), log, gate, "wdl_long"))
        options = engine, AnalysisSearchSettings(AnalysisSearchMode.INFINITE)
        resources.enter_context(patch.object(window, "_choose_analysis_settings", return_value=options))
        if not window.request_analysis():
            raise RuntimeError("確認用のAI検討を開始できません。")
    else:
        mode = "wdl_archive" if scenario == "archive" else "wdl_record"
        engine = AnalysisEngine(sys.executable, ("-u", str(FIXTURES / "analysis_engine.py"), log, gate,
                                                mode, "name MultiPV type spin default 1 min 1 max 8"))
        settings = AnalysisSearchSettings()
        if scenario == "archive":
            settings = AnalysisSearchSettings(AnalysisSearchMode.DEPTH, 3)
            resources.enter_context(patch.object(window, "_choose_record_resume_engine", return_value=engine))
        window._record_options = engine, settings
        if not window.show_record_analysis():
            raise RuntimeError("確認用の棋譜解析パネルを開けません。")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("live", "study", "record", "legacy", "archive",
                                             "experimental", "experimental-archive"))
    parser.add_argument("--theme", choices=("light", "dark"), default="light")
    parser.add_argument("--work-dir", type=Path, help="棋譜と模擬USIの起動条件を再起動後も使う場所")
    args = parser.parse_args()
    if args.scenario == "archive" and args.work_dir is None:
        parser.error("archive には再起動時に同じ --work-dir を指定してください。")
    app = QApplication([])
    app.setStyle("Fusion")
    app.setPalette(analysis_palette(args.theme == "dark"))
    if QFontDatabase.addApplicationFont("C:/Windows/Fonts/meiryo.ttc") >= 0:
        app.setFont(QFont("Meiryo UI", 9))
    with ExitStack() as resources:
        if args.work_dir is None:
            folder = Path(resources.enter_context(TemporaryDirectory(prefix="roku-wdl-manual-")))
        else:
            folder = args.work_dir.resolve()
            folder.mkdir(parents=True, exist_ok=True)
        window = MainWindow(kifu_settings=QSettings(str(folder / "settings.ini"), QSettings.Format.IniFormat))
        window.setWindowTitle("66将棋GUI ｜ 模擬USI・検証用")
        window.resize(1140, 780)
        window.show()
        open_scenario(window, args.scenario, folder, resources)
        return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
