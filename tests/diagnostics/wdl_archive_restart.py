"""Save WDL checkpoints, then reload and resume in a second GUI process."""

import argparse
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from source.controller.record_analysis_controller import RecordAnalysisState
from source.engine.usi_parser import EXPERIMENTAL_MODEL_ID, ExperimentalWDLSource, WinDrawLoss
from source.kifu.record_analysis import PositionWinRate, RecordAnalysis
from source.kifu.record_analysis_file import RecordAnalysisArchive, load_record_analysis, save_record_analysis
from test_record_analysis import between
from test_record_analysis_file import without_v2_fields, write_archive
from test_record_analysis_gui import RecordAnalysisGuiTest


def open_analysis(driver):
    replay = driver.open_file(driver.root / "game.ki2")
    assert driver.window.show_record_analysis()
    return replay.prepared


def save_rows(driver):
    driver.v2()
    driver.start("wdl_archive", bounds=(10, 15))
    driver.wait(lambda: len(driver.commands("go ")) == 4)
    driver.panel.stop_button.click()
    driver.wait(driver.panel.save_button.isEnabled)
    assert driver.batch.state is RecordAnalysisState.PAUSED
    checkpoint = driver.root / "partial-v2.analysis.json"
    driver.file_operation(checkpoint, save=True)
    legacy = without_v2_fields(json.loads(checkpoint.read_bytes()))
    write_archive(driver.root / "partial-v1.analysis.json", legacy)
    driver.window._close_record_analysis(discard_confirmed=True)
    driver.wait(lambda: not driver.batch.busy and driver.window.replay_panel.analysis_button.isEnabled())
    driver.start("wdl", bounds=(4, 4))
    driver.wait_complete()
    model = driver.batch.analysis
    result = model.result(4)
    candidate = result.candidates[0]
    source = ExperimentalWDLSource("e" * 64, "検証用の参考値。正式な精度は未確認です。")
    estimate = PositionWinRate(result.win_rate.engine,
                               WinDrawLoss("v1", EXPERIMENTAL_MODEL_ID, "placement", 532, 28, 440, source),
                               result.win_rate.pv_first, candidate.progress.depth)
    candidate = replace(candidate, progress=replace(candidate.progress, nodes=12_000), win_rate=estimate)
    archive = RecordAnalysis(model.prepared, between(4, 6), model.settings)
    archive.store_result(4, replace(result, candidates=(candidate, *result.candidates[1:])))
    save_record_analysis(driver.root / "experimental.analysis.json",
                         RecordAnalysisArchive(archive, driver.batch.archive_engine), None)
    print(json.dumps({"save_pid": os.getpid(), "ordinary_rows": 3, "experimental": source.accuracy}, ensure_ascii=False))


def resume_rows(driver):
    replay = open_analysis(driver)
    path = driver.root / "game.ki2"
    original = sha256(path.read_bytes()).hexdigest()
    live_before = driver.window.controller.capture_match_record()

    previous_go = driver.commands("go ")
    v1 = driver.root / "partial-v1.analysis.json"
    driver.file_operation(v1, save=False)
    assert driver.batch.analysis.result(12).win_rate is None
    assert driver.commands("go ") == previous_go

    checkpoint = driver.root / "partial-v2.analysis.json"
    expected = load_record_analysis(checkpoint, replay).positions
    driver.file_operation(checkpoint, save=False)
    row = driver.batch.analysis.result(12)
    assert driver.batch.analysis.saved_results() == expected
    assert driver.commands("go ") == previous_go
    with patch.object(driver.window, "_choose_record_resume_engine", return_value=driver.engine("wdl_archive")):
        driver.panel.resume_button.click()
    driver.wait_complete()
    assert driver.batch.analysis.result(12) == row
    ordinary_new = driver.batch.analysis.result(13).win_rate
    assert ordinary_new.wdl.model_id == row.win_rate.wdl.model_id
    assert ordinary_new.engine.run_id != row.win_rate.engine.run_id
    driver.file_operation(driver.root / "complete-v2.analysis.json", save=True)

    experimental = driver.root / "experimental.analysis.json"
    driver.file_operation(experimental, save=False)
    estimate = driver.batch.analysis.result(4).win_rate
    assert estimate.wdl.experimental.accuracy.startswith("検証用")
    assert estimate.wdl.model_id == EXPERIMENTAL_MODEL_ID
    copy = driver.root / "experimental-copy.analysis.json"
    driver.file_operation(copy, save=True)
    assert json.loads(copy.read_bytes()) == json.loads(experimental.read_bytes())
    previous_go = driver.commands("go ")
    with patch.object(driver.window.file_actions.dialogs, "confirm", return_value=False) as confirm:
        driver.panel.resume_button.click()
        confirm.assert_called_once()
    assert driver.commands("go ") == previous_go
    with patch.object(driver.window, "_choose_record_resume_engine", return_value=driver.engine("wdl")):
        driver.panel.resume_button.click()
    driver.wait_complete()
    assert driver.batch.analysis.result(4).win_rate == estimate
    assert driver.batch.analysis.result(5).win_rate.wdl.experimental is None
    assert not any("RokuRokuAllowExperimentalWDL" in line for line in driver.commands())
    assert sha256(path.read_bytes()).hexdigest() == original
    assert driver.window.controller.capture_match_record() == live_before
    print(json.dumps({"resume_pid": os.getpid(), "v1_wdl_missing": True, "ordinary_model": ordinary_new.wdl.model_id,
                      "old_run_id": row.win_rate.engine.run_id, "new_run_id": ordinary_new.engine.run_id,
                      "experimental_run_id": estimate.engine.run_id, "accuracy": estimate.wdl.experimental.accuracy,
                      "experimental_resume_outputs": 0}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("save", "resume"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    RecordAnalysisGuiTest.setUpClass()
    driver = RecordAnalysisGuiTest()
    driver.root = args.directory.resolve()
    driver.root.mkdir(parents=True, exist_ok=True)
    driver.log, driver.gate, driver.evaluation = driver.root / "batch.log", driver.root / "gate", None
    driver._create_window()
    try:
        {"save": save_rows, "resume": resume_rows}[args.action](driver)
    finally:
        driver.doCleanups()
        RecordAnalysisGuiTest.doClassCleanups()


if __name__ == "__main__":
    main()
