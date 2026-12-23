"""Re-run established clock/search cases with temporary engine and GUI settings."""

import argparse
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest.mock import patch

import stage5_gui as stage
from PySide6.QtCore import QSettings

from source.gui.kifu_dialogs import SaveChoice
from source.kifu.ki2_reader import load_ki2
from source.kifu.ki2_writer import Ki2OutputFormat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=int, choices=(1, 2, 3, 5, 6, 7))
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    nnue, material = stage.NNUE, stage.MATERIAL
    with TemporaryDirectory(prefix="roku-wdl-legacy-") as folder, args.log.open("w", encoding="utf-8") as stream:
        root = Path(folder)
        stage.NNUE = root / "nnue" / nnue.name
        stage.MATERIAL = root / "material" / material.name
        if args.case != 1:
            shutil.copytree(nnue.parent, stage.NNUE.parent, ignore=shutil.ignore_patterns("*.pdb", "*.log", "io_log.txt"))
        if args.case == 7:
            stage.MATERIAL.parent.mkdir()
            shutil.copy2(material, stage.MATERIAL)
            for dll in nnue.parent.glob("*.dll"):
                shutil.copy2(dll, stage.MATERIAL.parent)
        product_window = stage.MainWindow
        with patch.object(stage, "MainWindow",
                          lambda: product_window(kifu_settings=QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat))):
            run = stage.Run(stream)
        try:
            stage.cases(run, args.case)
            if args.case == 1:
                captured = run.controller.capture_match_record()
                target = root / "manual.ki2"
                run.window._suspend_game_result()
                with patch.object(run.window.file_actions.dialogs, "choose_save",
                                  return_value=SaveChoice(str(target), Ki2OutputFormat.ENRICHED)):
                    assert run.window.file_actions.save()
                run.wait(lambda: not run.window.file_actions.saves.busy and target.is_file())
                saved = load_ki2(target)
                assert saved.record == captured.record
                assert saved.facts.final_position_key == captured.position_key
                run.emit("manual_save_verified", plies=run.ply)
            run.emit("checks_passed", case=args.case)
        finally:
            run.close()


if __name__ == "__main__":
    main()
